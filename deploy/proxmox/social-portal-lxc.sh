#!/usr/bin/env bash
# =============================================================================
#  social-portal-lxc.sh
#  Proxmox VE: creates a small always-on LXC container running social-portal -
#  your Instagram DM inbox with email alerts, a post scheduler and summary
#  emails, reachable only on your home network.
#
#  Run on the Proxmox host as root:
#      bash social-portal-lxc.sh
#  Update to the newest code from the repository (keeps all data and settings):
#      bash social-portal-lxc.sh --reprovision <CTID>
#  All options:  bash social-portal-lxc.sh --help
# =============================================================================
set -Eeuo pipefail

# The repository the container installs from. Set it once to your fork, e.g.
#   REPO_URL=https://github.com/<you>/social-portal.git
# (when this script runs from a clone of the repo, its 'origin' is used automatically)
REPO_URL="${REPO_URL:-https://github.com/YOUR-GITHUB-USER/social-portal.git}"
REPO_REF="${REPO_REF:-main}"              # branch, tag or commit
APP_DIR=/opt/social-portal

CT_HOSTNAME="${CT_HOSTNAME:-social-portal}"
CT_TAGS="${CT_TAGS:-homelab;social}"      # no "ai" tag: the AI containers' exclusive mode leaves it alone
TLS="${TLS:-auto}"                        # auto = HTTPS if homelab-certs is set up on this host; 1 = require; 0 = HTTP
PORTAL_PORT="${PORTAL_PORT:-}"            # empty = 443 with HTTPS, 80 without
CERT_NAMES="${CERT_NAMES:-}"              # DNS names for the certificate [<hostname>.home.arpa]
HOMELAB_CA_DIR="${HOMELAB_CA_DIR:-/root/homelab-ca}"

# resources: the portal needs ~150 MB RAM; uploads of reels need some disk
RESIZE=0
if [[ -n "${CORES:-}${MEMORY_MB:-}${SWAP_MB:-}" ]]; then RESIZE=1; fi
CORES="${CORES:-1}"
MEMORY_MB="${MEMORY_MB:-1024}"
SWAP_MB="${SWAP_MB:-512}"
DISK_GB="${DISK_GB:-16}"
CPU_UNITS="${CPU_UNITS:-100}"
ONBOOT="${ONBOOT:-1}"

CTID="${CTID:-}"
STORAGE="${STORAGE:-}"
TEMPLATE_STORAGE="${TEMPLATE_STORAGE:-local}"
TEMPLATE_PREFIX="${TEMPLATE_PREFIX:-debian-13-standard}"
TEMPLATE="${TEMPLATE:-}"
BRIDGE="${BRIDGE:-vmbr0}"
IP_CONFIG="${IP_CONFIG:-dhcp}"
GATEWAY="${GATEWAY:-}"
VLAN_TAG="${VLAN_TAG:-}"
SSH_PUBKEY_FILE="${SSH_PUBKEY_FILE:-}"
ROOT_PASSWORD="${ROOT_PASSWORD:-}"
ASSUME_YES="${ASSUME_YES:-0}"
NOTES_DIR="${NOTES_DIR:-/root/homelab-ai}"

usage() {
  cat <<EOF
Usage: $0 [--yes] [--reprovision CTID]

Creates an unprivileged Debian LXC container running social-portal, installed
from ${REPO_URL} (${REPO_REF}).

  -y, --yes            don't ask questions (use defaults / environment variables)
  --reprovision CTID   update an existing container to the newest code and
                       re-run the setup (data and settings are kept)

Portal settings:
  REPO_URL      [$REPO_URL]
  REPO_REF      [$REPO_REF]  branch, tag or commit
  TLS           [$TLS]  auto | 1 | 0  (HTTPS with a certificate from homelab-certs)
  PORTAL_PORT   [${PORTAL_PORT:-443 with HTTPS, 80 without}]
  CERT_NAMES    [${CERT_NAMES:-<hostname>.home.arpa}]  extra DNS names for the certificate
  CT_HOSTNAME   [$CT_HOSTNAME]

Container settings:
  CTID              [${CTID:-next free}]
  STORAGE           [${STORAGE:-ask}]  storage for the container disk
  TEMPLATE_STORAGE  [$TEMPLATE_STORAGE]
  TEMPLATE_PREFIX   [$TEMPLATE_PREFIX]
  BRIDGE            [$BRIDGE]
  IP_CONFIG         [$IP_CONFIG]  "dhcp" or "192.168.1.50/24" (then also GATEWAY=...)
  VLAN_TAG          [${VLAN_TAG:-none}]
  CORES             [$CORES]
  MEMORY_MB         [$MEMORY_MB]
  SWAP_MB           [$SWAP_MB]
  DISK_GB           [$DISK_GB]
  CPU_UNITS         [$CPU_UNITS]
  ONBOOT            [$ONBOOT]  start at boot (it should: it watches your inbox)
  SSH_PUBKEY_FILE   [${SSH_PUBKEY_FILE:-none}]
  ROOT_PASSWORD     [${ROOT_PASSWORD:-generated}]
EOF
}

# ---------------------------------------------------------------------------
# Helpers (same conventions as the ai-*-lxc.sh scripts)
# ---------------------------------------------------------------------------
if [[ -t 1 ]]; then
  BOLD=$'\e[1m'; GRN=$'\e[32m'; YLW=$'\e[33m'; RED=$'\e[31m'; RST=$'\e[0m'
else
  BOLD=''; GRN=''; YLW=''; RED=''; RST=''
fi
msg()  { printf '%s==>%s %s\n' "${BOLD}${GRN}" "${RST}" "$*"; }
warn() { printf '%s!!  %s%s\n' "${YLW}" "$*" "${RST}" >&2; }
die()  { printf '%sxx  %s%s\n' "${RED}" "$*" "${RST}" >&2; exit 1; }

CTID_CREATED=""
on_err() {
  local rc=$? line=$1
  printf '%sxx  failed (exit %s) at line %s: %s%s\n' "${RED}" "$rc" "$line" "$BASH_COMMAND" "${RST}" >&2
  if [[ -n "$CTID_CREATED" ]]; then
    printf '    Container %s was left in place so you can inspect it (pct enter %s).\n' "$CTID_CREATED" "$CTID_CREATED" >&2
    printf '    Fix the problem and re-run only the setup with:  %s --reprovision %s\n' "$0" "$CTID_CREATED" >&2
    printf '    Or remove it with:  pct stop %s; pct destroy %s --purge\n' "$CTID_CREATED" "$CTID_CREATED" >&2
  fi
}
trap 'on_err $LINENO' ERR

REPROVISION_ID=""
parse_args() {
  while (($#)); do
    case "$1" in
      -h|--help) usage; exit 0 ;;
      -y|--yes) ASSUME_YES=1 ;;
      --reprovision) REPROVISION_ID="${2:-}"; [[ -n "$REPROVISION_ID" ]] || die "--reprovision needs a container ID"; shift ;;
      *) die "unknown option '$1' (try --help)" ;;
    esac
    shift
  done
}

interactive() { [[ -t 0 && "$ASSUME_YES" != 1 ]]; }

confirm() {
  interactive || return 0
  local a
  read -r -p "$1 [Y/n] " a
  [[ -z "$a" || "$a" =~ ^[Yy] ]]
}

gen_secret() { openssl rand -base64 30 | tr -dc 'A-Za-z0-9' | cut -c1-"${1:-20}"; }

ct_name() { pct config "$1" 2>/dev/null | awk '/^hostname:/ {print $2}'; }

resolve_repo() {
  if [[ "$REPO_URL" == *YOUR-GITHUB-USER* ]]; then
    local here origin=""
    here=$(dirname "$(realpath "${BASH_SOURCE[0]}" 2>/dev/null)" 2>/dev/null) || here=""
    if [[ -f "$here/social-portal-lxc.sh" ]] && command -v git >/dev/null 2>&1; then
      origin=$(git -C "$here" remote get-url origin 2>/dev/null || true)
    fi
    if [[ "$origin" =~ ^git@github\.com:(.+)$ ]]; then origin="https://github.com/${BASH_REMATCH[1]}"; fi
    [[ "$origin" == https://* ]] || die "set REPO_URL to your repository, e.g.
    REPO_URL=https://github.com/<you>/social-portal.git bash $0
  (or edit the REPO_URL line near the top of this script and commit it)"
    REPO_URL=$origin
  fi
  [[ "$REPO_URL" == https://* ]] || die "REPO_URL must be an https:// address (the container clones it without credentials)"
  [[ "$REPO_REF" =~ ^[A-Za-z0-9._/-]+$ ]] || die "REPO_REF '$REPO_REF' contains unexpected characters"
}

preflight() {
  [[ $EUID -eq 0 ]] || die "run this as root on the Proxmox VE host"
  local c
  for c in pct pveam pvesm pvesh openssl; do
    command -v "$c" >/dev/null 2>&1 || die "'$c' not found - this script must run on a Proxmox VE host"
  done
  [[ "$(uname -m)" == x86_64 ]] || die "an x86_64 Proxmox host is required"
  local bridges
  bridges=$(ip -o link show type bridge 2>/dev/null | awk -F': ' '{print $2}')
  grep -qx "$BRIDGE" <<<"$bridges" || die "bridge '$BRIDGE' not found (set BRIDGE=...; available: $(xargs <<<"$bridges"))"
  if [[ "$IP_CONFIG" != dhcp ]]; then
    [[ "$IP_CONFIG" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}/[0-9]{1,2}$ ]] || die "IP_CONFIG must be 'dhcp' or an address in CIDR form such as 192.168.1.50/24"
    [[ -n "$GATEWAY" ]] || die "set GATEWAY=... when using a static IP_CONFIG"
  fi
  [[ "$CORES" =~ ^[0-9]+$ && "$MEMORY_MB" =~ ^[0-9]+$ && "$DISK_GB" =~ ^[0-9]+$ && "$SWAP_MB" =~ ^[0-9]+$ && "$CPU_UNITS" =~ ^[0-9]+$ ]] \
    || die "CORES, MEMORY_MB, DISK_GB, SWAP_MB and CPU_UNITS must be whole numbers"
  ((MEMORY_MB >= 512)) || die "MEMORY_MB must be at least 512"
  [[ "$ONBOOT" == 0 || "$ONBOOT" == 1 ]] || die "ONBOOT must be 0 or 1"
  [[ "$TLS" == auto || "$TLS" == 0 || "$TLS" == 1 ]] || die "TLS must be auto, 0 or 1"
  if [[ -n "$PORTAL_PORT" ]]; then
    [[ "$PORTAL_PORT" =~ ^[0-9]+$ && "$PORTAL_PORT" -ge 1 && "$PORTAL_PORT" -le 65535 ]] || die "PORTAL_PORT must be a port number"
  fi
  [[ "$CT_HOSTNAME" =~ ^[a-z0-9][a-z0-9-]*$ ]] || die "CT_HOSTNAME may only use lowercase letters, digits and '-'"
}

choose_ctid() {
  if [[ -n "$CTID" ]]; then
    pvesh get /cluster/nextid --vmid "$CTID" >/dev/null 2>&1 || die "ID $CTID is already in use"
  else
    CTID=$(pvesh get /cluster/nextid)
  fi
}

choose_storage() {
  local rows best
  rows=$(pvesm status --content rootdir 2>/dev/null | awk 'NR>1 && $3=="active" {printf "%s %s %d\n", $1, $2, $6/1048576}')
  [[ -n "$rows" ]] || die "no active storage accepts container disks (content type 'rootdir')"
  best=$(awk 'BEGIN{m=-1} $3>m {m=$3; n=$1} END{print n}' <<<"$rows")
  if [[ -z "$STORAGE" ]] && interactive; then
    printf '%sStorages that can hold the container disk%s:\n' "$BOLD" "$RST"
    awk '{printf "    %-20s %-10s %6d GiB free\n", $1, $2, $3}' <<<"$rows"
    read -r -p "Storage to use [$best]: " STORAGE
  fi
  STORAGE="${STORAGE:-$best}"
  local free
  free=$(awk -v s="$STORAGE" '$1==s {print $3}' <<<"$rows")
  [[ -n "$free" ]] || die "storage '$STORAGE' doesn't exist or can't hold containers (choices: $(awk '{print $1}' <<<"$rows" | xargs))"
  if (( free < DISK_GB )); then
    warn "storage '$STORAGE' reports ${free} GiB free but the container disk is ${DISK_GB} GiB"
    confirm "Continue anyway?" || die "aborted"
  fi
}

ensure_template() {
  local tstores have avail
  tstores=$(pvesm status --content vztmpl 2>/dev/null | awk 'NR>1 {print $1}')
  grep -qx "$TEMPLATE_STORAGE" <<<"$tstores" || die "storage '$TEMPLATE_STORAGE' can't hold templates (set TEMPLATE_STORAGE to one of: $(xargs <<<"$tstores"))"
  if [[ -z "$TEMPLATE" ]]; then
    pveam update >/dev/null 2>&1 || warn "'pveam update' failed - using the cached template index"
    avail=$(pveam available --section system 2>/dev/null || true)
    TEMPLATE=$(awk -v p="^${TEMPLATE_PREFIX}_" '$2 ~ p && $2 ~ /_amd64\.tar/ {print $2}' <<<"$avail" | sort -V | tail -n 1)
    [[ -n "$TEMPLATE" ]] || die "no amd64 '${TEMPLATE_PREFIX}' template found by 'pveam available' (check the host's internet access)"
  fi
  [[ "$TEMPLATE" == *_amd64.tar* ]] || die "TEMPLATE '$TEMPLATE' is not an amd64 template"
  have=$(pveam list "$TEMPLATE_STORAGE" 2>/dev/null || true)
  if ! grep -qF "vztmpl/${TEMPLATE}" <<<"$have"; then
    msg "Downloading container template ${TEMPLATE}"
    pveam download "$TEMPLATE_STORAGE" "$TEMPLATE" >/dev/null
  fi
}

create_ct() {
  local net="name=eth0,bridge=${BRIDGE}"
  if [[ "$IP_CONFIG" == dhcp ]]; then net+=",ip=dhcp"; else net+=",ip=${IP_CONFIG},gw=${GATEWAY}"; fi
  [[ -z "$VLAN_TAG" ]] || net+=",tag=${VLAN_TAG}"
  [[ -n "$ROOT_PASSWORD" ]] || ROOT_PASSWORD=$(gen_secret 20)
  local args=(
    --hostname "$CT_HOSTNAME" --ostype debian --unprivileged 1 --features nesting=1
    --cores "$CORES" --memory "$MEMORY_MB" --swap "$SWAP_MB"
    --rootfs "${STORAGE}:${DISK_GB}" --net0 "$net"
    --onboot "$ONBOOT" --cpuunits "$CPU_UNITS" --timezone host --tags "$CT_TAGS" --password "$ROOT_PASSWORD"
  )
  if [[ -n "$SSH_PUBKEY_FILE" ]]; then
    [[ -r "$SSH_PUBKEY_FILE" ]] || die "SSH_PUBKEY_FILE '$SSH_PUBKEY_FILE' is not readable"
    args+=(--ssh-public-keys "$SSH_PUBKEY_FILE")
  fi
  msg "Creating container ${CTID} (${CT_HOSTNAME}) on ${STORAGE}"
  pct create "$CTID" "${TEMPLATE_STORAGE}:vztmpl/${TEMPLATE}" "${args[@]}" >/dev/null
  CTID_CREATED=$CTID
  local arch
  arch=$(pct config "$CTID" | awk '/^arch:/ {print $2}')
  [[ -z "$arch" || "$arch" == amd64 ]] || die "container ${CTID} was built from an ${arch} template and can't run here. Remove it (pct destroy ${CTID} --purge) and run this script again"
}

grow_disk() {  # on --reprovision: grow the root disk to DISK_GB if it is smaller (never shrinks)
  local size num unit cur
  size=$(pct config "$CTID" | sed -n 's/^rootfs:.*size=\([0-9.]*[KMGT]\).*/\1/p')
  [[ -n "$size" ]] || return 0
  num=${size%[KMGT]} unit=${size: -1}
  case "$unit" in
    K) cur=$(awk -v n="$num" 'BEGIN { printf "%d", n / 1048576 }') ;;
    M) cur=$(awk -v n="$num" 'BEGIN { printf "%d", n / 1024 }') ;;
    G) cur=${num%.*} ;;
    T) cur=$(awk -v n="$num" 'BEGIN { printf "%d", n * 1024 }') ;;
  esac
  if ((cur < DISK_GB)); then
    msg "Growing the container's disk from ${cur} GB to ${DISK_GB} GB"
    pct resize "$CTID" rootfs "${DISK_GB}G" >/dev/null || warn "couldn't grow the disk - check free space on its storage"
  fi
}

CT_IP=""
start_ct() {
  if [[ "$(pct status "$CTID")" != *running* ]]; then
    pct start "$CTID"
  fi
  local i ip=""
  for ((i = 0; i < 60; i++)); do
    ip=$(pct exec "$CTID" -- sh -c "ip -4 -o addr show scope global | awk '{print \$4}' | cut -d/ -f1 | head -n 1" 2>/dev/null || true)
    [[ -n "$ip" ]] && break
    sleep 2
  done
  [[ -n "$ip" ]] || die "the container got no IPv4 address within 2 minutes (check BRIDGE / IP_CONFIG / your DHCP server)"
  CT_IP=$ip
  for ((i = 0; i < 30; i++)); do
    pct exec "$CTID" -- getent hosts github.com >/dev/null 2>&1 && return 0
    sleep 2
  done
  die "the container has an address (${CT_IP}) but can't resolve github.com - check DNS/internet on the host"
}

# --- HTTPS with the homelab CA (homelab-certs.sh) ---------------------------------
HOMELAB_CERTS=""
TLS_ON=0
find_homelab_certs() {
  local c
  for c in "$(command -v homelab-certs 2>/dev/null || true)" /usr/local/sbin/homelab-certs; do
    if [[ -n "$c" && -x "$c" ]]; then HOMELAB_CERTS=$c; break; fi
  done
  [[ -n "$HOMELAB_CERTS" && -r "$HOMELAB_CA_DIR/ca.crt" ]]
}

decide_tls() {
  TLS_ON=0
  [[ "$TLS" != 0 ]] || return 0
  if find_homelab_certs; then
    TLS_ON=1
  elif [[ "$TLS" == 1 ]]; then
    die "TLS=1 but homelab-certs isn't set up on this host (run homelab-certs.sh first, or use TLS=0)"
  fi
}

cert_ok() {  # the existing certificate covers this address and is valid for 60+ more days
  local dir="$HOMELAB_CA_DIR/$CT_HOSTNAME"
  [[ -r "$dir/fullchain.pem" && -r "$dir/key.pem" ]] || return 1
  openssl x509 -in "$dir/cert.pem" -noout -checkend $((60 * 86400)) >/dev/null 2>&1 || return 1
  openssl x509 -in "$dir/cert.pem" -noout -ext subjectAltName 2>/dev/null | grep -Eq "IP Address:${CT_IP//./\\.}(,|\$)"
}

push_certificate() {
  local dir="$HOMELAB_CA_DIR/$CT_HOSTNAME" names
  if ! cert_ok; then
    msg "Issuing a certificate for ${CT_IP} from your homelab CA"
    names=${CERT_NAMES:-${CT_HOSTNAME}.home.arpa}
    # shellcheck disable=SC2086  # CERT_NAMES is a space-separated list
    "$HOMELAB_CERTS" --issue "$CT_HOSTNAME" "$CT_IP" $names >/dev/null
  fi
  pct exec "$CTID" -- install -d -m 0700 /root/portal-tls
  pct push "$CTID" "$dir/fullchain.pem" /root/portal-tls/fullchain.pem --perms 0600
  pct push "$CTID" "$dir/key.pem" /root/portal-tls/key.pem --perms 0600
}

# --- code and setup inside the container ------------------------------------------------
install_portal() {
  msg "Installing git in the container"
  pct exec "$CTID" -- env DEBIAN_FRONTEND=noninteractive sh -c \
    'apt-get update -qq && apt-get install -y -qq --no-install-recommends git ca-certificates >/dev/null'
  msg "Fetching ${REPO_URL} (${REPO_REF})"
  # shellcheck disable=SC2016  # expands inside the container
  pct exec "$CTID" -- env "REPO_URL=${REPO_URL}" "REPO_REF=${REPO_REF}" "APP_DIR=${APP_DIR}" bash -c '
    set -euo pipefail
    if [ -d "$APP_DIR/.git" ]; then
      git -C "$APP_DIR" remote set-url origin "$REPO_URL"
    else
      rm -rf "$APP_DIR"
      git clone -q "$REPO_URL" "$APP_DIR"
    fi
    cd "$APP_DIR"
    git fetch -q --prune --tags origin "+refs/heads/*:refs/remotes/origin/*"
    git reset -q --hard
    if git rev-parse -q --verify "origin/$REPO_REF^{commit}" >/dev/null; then
      git checkout -q -B "$REPO_REF" "origin/$REPO_REF"
    else
      git checkout -q --detach "$REPO_REF"
    fi
    echo "    now at $(git log -1 --format="%h %s (%cd)" --date=short)"
  '
  local env=(DEBIAN_FRONTEND=noninteractive LC_ALL=C.UTF-8)
  [[ -z "$PORTAL_PORT" ]] || env+=("PORTAL_PORT=${PORTAL_PORT}")
  if ((TLS_ON)); then
    env+=(PORTAL_TLS_CERT=/root/portal-tls/fullchain.pem PORTAL_TLS_KEY=/root/portal-tls/key.pem)
  elif [[ "$TLS" == 0 ]]; then
    env+=(PORTAL_TLS=0)
  fi
  msg "Running the installer inside container ${CTID}"
  pct exec "$CTID" -- env "${env[@]}" bash "${APP_DIR}/deploy/install.sh"
  if ((TLS_ON)); then pct exec "$CTID" -- rm -rf /root/portal-tls; fi
}

save_notes() {
  mkdir -p "$NOTES_DIR"; chmod 700 "$NOTES_DIR"
  NOTES_FILE="${NOTES_DIR}/${CT_HOSTNAME}-${CTID}.txt"
  ( umask 077; printf '%s\n' "$1" >"$NOTES_FILE" )
}

recall_root_password() {
  [[ -n "$ROOT_PASSWORD" ]] && return 0
  ROOT_PASSWORD=$(sed -n 's/^Root password: //p' "${NOTES_DIR}/${CT_HOSTNAME}-${CTID}.txt" 2>/dev/null | head -n 1 || true)
  ROOT_PASSWORD=${ROOT_PASSWORD:-unchanged}
}

web_url_of_repo() {  # https://github.com/x/y.git -> https://github.com/x/y
  local u=${REPO_URL%.git}
  printf '%s' "${u%/}"
}

main() {
  parse_args "$@"
  preflight
  resolve_repo

  if [[ -n "$REPROVISION_ID" ]]; then
    CTID=$REPROVISION_ID
    pct config "$CTID" >/dev/null 2>&1 || die "container $CTID doesn't exist"
    CT_HOSTNAME=$(ct_name "$CTID")
    if ((RESIZE)); then
      msg "Setting container ${CTID} to ${CORES} core(s) / ${MEMORY_MB} MiB RAM"
      pct set "$CTID" --cores "$CORES" --memory "$MEMORY_MB" --swap "$SWAP_MB" >/dev/null
    fi
    grow_disk
    msg "Updating container ${CTID} (${CT_HOSTNAME})"
  else
    choose_ctid
    choose_storage
    ensure_template
    printf '\n%sAbout to create:%s\n' "$BOLD" "$RST"
    printf '    %-18s %s\n' "Container ID" "$CTID" "Hostname" "$CT_HOSTNAME" "Template" "$TEMPLATE" \
      "Disk" "${STORAGE}:${DISK_GB}G" "CPU / RAM" "${CORES} core(s), ${MEMORY_MB} MiB (+${SWAP_MB} MiB swap)" \
      "Network" "${BRIDGE}, ${IP_CONFIG}${GATEWAY:+ gw ${GATEWAY}}${VLAN_TAG:+ vlan ${VLAN_TAG}}" \
      "Start at boot" "$([[ "$ONBOOT" == 1 ]] && echo yes || echo no)" \
      "Code" "${REPO_URL} (${REPO_REF})"
    echo
    confirm "Create it?" || die "aborted"
    create_ct
  fi

  start_ct
  msg "Container is up at ${CT_IP}"
  decide_tls
  if ((TLS_ON)); then push_certificate; fi
  install_portal

  local code scheme port url
  code=$(pct exec "$CTID" -- social-portal setup-code 2>/dev/null | tail -n 1 || true)
  port=$(pct exec "$CTID" -- sh -c 'sed -n "s/^PORTAL_PORT=//p" /etc/social-portal/portal.env' | tail -n 1)
  scheme=http
  if pct exec "$CTID" -- grep -q '^PORTAL_TLS_CERT=.\+' /etc/social-portal/portal.env; then scheme=https; fi
  url="${scheme}://${CT_IP}"
  if [[ ! ( "$scheme" == https && "$port" == 443 ) && ! ( "$scheme" == http && "$port" == 80 ) ]]; then url+=":${port}"; fi
  [[ -z "$REPROVISION_ID" ]] || recall_root_password
  save_notes "Social portal: ${url}
Container: ${CTID} (${CT_HOSTNAME})
Root password: ${ROOT_PASSWORD:-unchanged}
Repository: ${REPO_URL} (${REPO_REF})"

  local docs cert_note=""
  docs="$(web_url_of_repo)/blob/${REPO_REF}/docs"
  if ((TLS_ON)); then cert_note=" - the certificate is for ${CT_IP}"; fi
  printf '\n%s%sSocial portal is ready%s\n' "$BOLD" "$GRN" "$RST"
  printf '    %-16s %s\n' "Open" "$url" "Container" "${CTID} (${CT_HOSTNAME}), starts at boot: $([[ "$ONBOOT" == 1 ]] && echo yes || echo no)" \
    "Root password" "${ROOT_PASSWORD:-unchanged}   (saved in ${NOTES_FILE})"
  if [[ "$code" != already* && -n "$code" ]]; then
    printf '    %-16s %s%s%s   (choose the portal password with it)\n' "Setup code" "$BOLD" "$code" "$RST"
  fi
  if ((TLS_ON)); then
    printf '    %-16s %s\n' "HTTPS" "certificate from your homelab CA for ${CT_IP} and ${CERT_NAMES:-${CT_HOSTNAME}.home.arpa}"
  elif [[ "$scheme" == https ]]; then
    printf '    %-16s %s\n' "HTTPS" "kept the existing certificate (homelab-certs wasn't found to renew it)"
  elif [[ "$TLS" == auto ]]; then
    printf '    %-16s %s\n' "HTTPS" "off - run homelab-certs.sh on this host, then --reprovision ${CTID}"
  fi
  if [[ -n "$REPROVISION_ID" && "$code" == already* ]]; then
    printf '\n  Updated. Data and settings are unchanged. Status:  pct exec %s -- social-portal status\n' "$CTID"
    return 0
  fi
  cat <<EOF

  Next steps (guides in ${docs}):
    1. Open the portal, enter the setup code and choose the portal password.
    2. Settings > Instagram: paste the access token from your Meta app   (meta-setup.md)
    3. Settings > Email: your SMTP account, then "send a test email"       (email-setup.md)
    4. Settings > Storage: the R2/S3 bucket for publishing, then "test"     (storage-setup.md)
  Give the container a fixed address (DHCP reservation on your router)${cert_note}.
  Optional: a Pi-hole Local DNS record ${CT_HOSTNAME}.home.arpa -> ${CT_IP}.
  Update later:   bash $0 --reprovision ${CTID}
  Status inside:  pct exec ${CTID} -- social-portal status
EOF
}

main "$@"
