#!/usr/bin/env bash
# ALOOZ HOSTING - one command installer and management panel
set -Eeuo pipefail

REPO_RAW="${REPO_RAW:-https://raw.githubusercontent.com/skphdgamer1/alooz-kvm-lxc-vps-deploy-bot-v1/main}"
APP=/opt/alooz
CONF=/etc/alooz/config.env
DATA=/var/lib/alooz
IMG=$DATA/pool.img
VG=aloozvg
SVC=alooz-bot
LOG=/var/log/alooz-install.log
C='\033[1;36m'; G='\033[1;32m'; R='\033[1;31m'; Y='\033[1;33m'; N='\033[0m'

ok()   { echo -e "${G}[OK]${N} $*"; }
warn() { echo -e "${Y}[!]${N} $*"; }
die()  { echo -e "${R}[X] $*${N}"; exit 1; }
ask()  { local __v; read -rp "$(echo -e "${C}$2${N} ")" __v </dev/tty || die "No terminal."; printf -v "$1" '%s' "$__v"; }

step() { # step "title" command... : spinner, one automatic retry, log on failure
  local title=$1; shift
  local try pid i f='|/-\'
  for try in 1 2; do
    ( set -e; "$@" ) >>"$LOG" 2>&1 &
    pid=$!; i=0
    while kill -0 "$pid" 2>/dev/null; do
      printf '\r%b[%s]%b %s ' "$C" "${f:i++%4:1}" "$N" "$title"; sleep 0.15
    done
    if wait "$pid"; then printf '\r'; ok "$title"; return 0; fi
    printf '\r'; warn "$title failed (attempt $try)"; sleep 3
    dpkg --configure -a >>"$LOG" 2>&1 || true
  done
  [[ ${SOFT:-0} == 1 ]] && return 1
  tail -n 25 "$LOG"; die "$title failed. Full log: $LOG"
}

# Like step, but a failure is reported in RC instead of ending the installer.
try_step() { set +e; SOFT=1 step "$@"; RC=$?; set -e; }

has_systemd() { [[ -d /run/systemd/system ]] && command -v systemctl >/dev/null; }
in_container() {
  if command -v systemd-detect-virt >/dev/null; then systemd-detect-virt -cq && return 0; fi
  [[ -f /.dockerenv || -f /run/.containerenv ]] || grep -qaE 'container=|docker|lxc|kubepods' /proc/1/environ /proc/1/cgroup 2>/dev/null
}
core_count() { lscpu -p=CORE,SOCKET 2>/dev/null | grep -v '^#' | sort -u | wc -l; }
cfg_get() { grep -m1 "^$1=" "$CONF" 2>/dev/null | cut -d= -f2- || true; }
cfg_set() { local t; t=$(grep -v "^$1=" "$CONF" || true); ( umask 077; printf '%s\n%s=%s\n' "$t" "$1" "$2" >"$CONF" ); }
has_vps() { [[ -f $DATA/db.json ]] && python3 -c 'import json,sys; sys.exit(0 if json.load(open(sys.argv[1]))["vps"] else 1)' "$DATA/db.json"; }

banner() {
  clear 2>/dev/null || true
  local art=(
'    _    _     ___   ___ _____'
'   / \  | |   / _ \ / _ \__  /'
'  / _ \ | |  | | | | | | |/ / '
' / ___ \| |__| |_| | |_| / /_ '
'/_/   \_\_____\___/ \___/____|'
''
' _   _  ___  ____ _____ ___ _   _  ____ '
'| | | |/ _ \/ ___|_   _|_ _| \ | |/ ___|'
'| |_| | | | \___ \ | |  | ||  \| | |  _ '
'|  _  | |_| |___) || |  | || |\  | |_| |'
'|_| |_|\___/|____/ |_| |___|_| \_|\____|')
  local colors=(31 33 32 36 34 35) i=0 line
  for line in "${art[@]}"; do
    printf '\033[1;%sm%s\033[0m\n' "${colors[i++%6]}" "$line"; sleep 0.09
  done
  echo
}

preflight() {
  [[ $EUID -eq 0 ]] || die "Run as root (sudo -i)."
  . /etc/os-release
  command -v apt-get >/dev/null || die "Ubuntu or Debian is required. Found: $PRETTY_NAME"
  [[ -e /dev/kvm ]] || warn "No /dev/kvm: KVM VPS will not work here, only LXC."
}

configure() {
  local token owner prefix ip api
  while true; do
    ask token "Discord bot token:"
    api=$(curl -fsS -m 20 -H @<(printf 'Authorization: Bot %s\n' "$token") \
          https://discord.com/api/v10/applications/@me 2>/dev/null) || { warn "Token rejected. Try again."; continue; }
    if ! python3 -c 'import json,sys; sys.exit(0 if json.load(sys.stdin).get("flags",0) & (3<<18) else 1)' <<<"$api"; then
      warn "Turn ON 'Message Content Intent' (Developer Portal > Bot), then enter the token again."; continue
    fi
    break
  done
  while true; do ask owner "Owner Discord ID:"; [[ $owner =~ ^[0-9]{15,21}$ ]] && break; warn "Numbers only (15-21 digits)."; done
  while true; do ask prefix "Bot prefix (example !):"; [[ $prefix =~ ^[^[:space:]\"\'\$\`\\/]{1,5}$ ]] && break; warn "1-5 characters, no space/quote/slash."; done
  while true; do
    ask ip "Server public IPv4:"
    python3 -c 'import ipaddress,sys; ipaddress.IPv4Address(sys.argv[1])' "$ip" 2>/dev/null && break
    warn "Not a valid IPv4."
  done
  local bind
  bind=$(ip -4 route get 1.1.1.1 2>/dev/null | grep -oP 'src \K[0-9.]+') || bind=0.0.0.0
  local keep='' k
  for k in STORAGE PORT_START PORT_END MAX_PORTS AUTO_TOOLS AUTO_NESTED DEDICATED_ONLY; do
    if [[ -n $(cfg_get "$k") ]]; then keep+="$k=$(cfg_get "$k")"$'\n'; fi
  done
  install -d -m 700 /etc/alooz
  ( umask 077; printf 'DISCORD_TOKEN=%s\nOWNER_ID=%s\nPREFIX=%s\nPUBLIC_IP=%s\nBIND_IP=%s\nDATA_DIR=%s\n' \
      "$token" "$owner" "$prefix" "$ip" "$bind" "$DATA" >"$CONF"; printf '%s' "$keep" >>"$CONF" )
  ok "Settings saved."
}

packages() {
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq
  apt-get install -y -qq -o DPkg::Lock::Timeout=600 python3 python3-venv curl ca-certificates \
    iproute2 procps tar xz-utils util-linux passwd
}

incus_packages() {
  export DEBIAN_FRONTEND=noninteractive
  local extra="qemu-system ovmf"
  [[ $(dpkg --print-architecture) == arm64 ]] && extra="qemu-system-arm qemu-efi-aarch64"
  [[ -e /dev/kvm ]] || extra=""
  # shellcheck disable=SC2086
  apt-get install -y -qq -o DPkg::Lock::Timeout=600 incus lxcfs lvm2 iptables $extra
  systemctl enable --now lxcfs
}

isolate_cpu() {
  # Keep host processes on their own core(s) so VPS cores are never shared.
  local host
  host=$(python3 - <<'PY'
import glob
cores = {}
for d in glob.glob('/sys/devices/system/cpu/cpu[0-9]*'):
    n = int(d.rsplit('cpu', 1)[1])
    try:
        key = tuple(int(open(f'{d}/topology/{f}').read()) for f in ('physical_package_id', 'core_id'))
    except OSError:
        continue
    cores.setdefault(key, []).append(n)
groups = sorted(sorted(c) for c in cores.values())
print(" ".join(map(str, sorted(x for g in groups[:1 if len(groups) <= 8 else 2] for x in g))))
PY
)
  # Incus gets its own slice, otherwise VMs would be trapped on the host cores.
  install -d /etc/systemd/system/incus.service.d
  printf '[Service]\nSlice=alooz.slice\n' >/etc/systemd/system/incus.service.d/alooz.conf
  systemctl daemon-reload
  systemctl enable --now incus.socket
  systemctl restart incus.service
  local unit
  for unit in system.slice user.slice init.scope; do
    systemctl set-property "$unit" "AllowedCPUs=$host"
  done
}

lvm_works() {
  lvcreate -y -Wy -L 64M -n alooz-test "$VG" >/dev/null 2>&1 || return 1
  lvremove -y "$VG/alooz-test" >/dev/null
}

lvm_fix_udev() { # some VPS kernels have no working udev: let LVM create device files itself
  if lvm_works; then return 0; fi
  [[ -f /etc/lvm/lvmlocal.conf && ! -f /etc/lvm/lvmlocal.conf.bak ]] && cp /etc/lvm/lvmlocal.conf /etc/lvm/lvmlocal.conf.bak
  printf 'activation {\n  udev_sync = 0\n  udev_rules = 0\n  verify_udev_operations = 1\n}\n' >/etc/lvm/lvmlocal.conf
  lvm_works
}

lvm_storage() {
  if ! vgs "$VG" >/dev/null 2>&1; then
    local free size loop
    free=$(df -BG --output=avail "$DATA" | tail -1 | tr -dc 0-9)
    size=$(( free - 15 ))
    (( size >= 30 )) || { echo "LVM pool needs 45GB free, found ${free}GB"; return 1; }
    [[ -e $IMG ]] || fallocate -l "${size}G" "$IMG"   # fully allocated, not sparse
    loop=$(losetup -j "$IMG" | cut -d: -f1 | head -1)
    [[ -n $loop ]] || loop=$(losetup -f --show "$IMG")
    pvcreate -y "$loop"
    vgcreate "$VG" "$loop"
  fi
  lvm_fix_udev || { echo "LVM cannot create volumes on this server."; return 1; }
  cat >/etc/systemd/system/alooz-pool.service <<EOF
[Unit]
Description=ALOOZ dedicated disk pool
DefaultDependencies=no
After=local-fs.target
Before=incus.service
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c 'losetup -j $IMG | grep -q . || losetup -f $IMG; vgchange -ay $VG'
[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable --now alooz-pool.service
}

drop_lvm() {
  local loop
  systemctl disable alooz-pool 2>/dev/null || true
  rm -f /etc/systemd/system/alooz-pool.service
  vgremove -fy "$VG" 2>/dev/null || true
  for loop in $(losetup -j "$IMG" 2>/dev/null | cut -d: -f1); do pvremove -ffy "$loop" || true; losetup -d "$loop" || true; done
  rm -f "$IMG"
}

storage() {
  install -d -m 711 "$DATA"
  # Keep what an existing install already uses.
  if incus storage show alooz >/dev/null 2>&1; then
    if vgs "$VG" >/dev/null 2>&1; then lvm_storage; fi
    return 0
  fi
  local rc
  set +e; ( set -e; lvm_storage ); rc=$?; set -e
  if (( rc == 0 )); then cfg_set STORAGE lvm
  elif has_vps; then echo "Disk pool error. VPS exist, so the pool was left untouched."; return 1
  else echo "Using directory storage (disk sizes are not enforced)."; drop_lvm; cfg_set STORAGE dir; fi
}

incus_setup() {
  incus admin waitready --timeout=120
  if ! incus storage show alooz >/dev/null 2>&1; then
    if [[ $(cfg_get STORAGE) == dir ]]; then incus storage create alooz dir
    else incus storage create alooz lvm source="$VG" lvm.use_thinpool=false; fi
  fi
  incus network show aloozbr0 >/dev/null 2>&1 || \
    incus network create aloozbr0 ipv4.address=10.77.0.1/16 ipv4.nat=true ipv6.address=none
  incus profile show alooz >/dev/null 2>&1 || incus profile create alooz
  incus profile device show alooz | grep -q '^root:' || incus profile device add alooz root disk pool=alooz path=/
  incus profile device show alooz | grep -q '^eth0:' || incus profile device add alooz eth0 nic network=aloozbr0 name=eth0
  # Allow VPS traffic through Docker / UFW firewalls if present
  if iptables -nL DOCKER-USER >/dev/null 2>&1; then
    iptables -C DOCKER-USER -i aloozbr0 -j ACCEPT 2>/dev/null || iptables -I DOCKER-USER -i aloozbr0 -j ACCEPT
    iptables -C DOCKER-USER -o aloozbr0 -j ACCEPT 2>/dev/null || iptables -I DOCKER-USER -o aloozbr0 -j ACCEPT
  fi
  if command -v ufw >/dev/null && ufw status | grep -q 'Status: active'; then
    ufw allow in on aloozbr0
    ufw route allow in on aloozbr0
    ufw route allow out on aloozbr0
    ufw allow 20000:29999/tcp
    ufw allow 20000:29999/udp
  fi
}

probe() { # Can this server really run a limited LXC container with network?
  incus delete alooz-probe --force >/dev/null 2>&1 || true
  incus init images:debian/12 alooz-probe --profile alooz -c security.nesting=true \
    -c security.idmap.isolated=true -c limits.memory=256MiB -c limits.memory.swap=false
  incus config set alooz-probe raw.lxc "lxc.cgroup2.memory.min=134217728"
  incus start alooz-probe
  local i rc=1
  for i in $(seq 1 30); do
    if incus exec alooz-probe -- getent hosts deb.debian.org >/dev/null 2>&1; then rc=0; break; fi
    sleep 2
  done
  incus delete alooz-probe --force
  return $rc
}

drop_incus() { # remove a half-made setup so it does not hold disk space
  if command -v incus >/dev/null; then
    incus delete alooz-probe --force 2>/dev/null || true
    incus profile delete alooz 2>/dev/null || true
    incus network delete aloozbr0 2>/dev/null || true
    incus storage delete alooz 2>/dev/null || true
  fi
  drop_lvm
}

host_modules() { # Docker and nested virtualisation inside VPS
  local m
  for m in overlay br_netfilter nf_nat ip_tables ip6_tables vhost_net vhost_vsock; do modprobe "$m" 2>/dev/null || true; done
  printf '%s\n' overlay br_netfilter nf_nat ip_tables ip6_tables vhost_net vhost_vsock >/etc/modules-load.d/alooz.conf
  # takes effect after the next reboot if KVM is already in use
  printf 'options kvm_intel nested=1\noptions kvm_amd nested=1\n' >/etc/modprobe.d/alooz-nested.conf
  systemctl restart incus # Incus only detects new modules when it starts
}

setup_backend() {
  has_systemd && [[ -f /sys/fs/cgroup/cgroup.controllers ]] ||
    die "This server cannot run LXC/KVM (no systemd or cgroup v2). Use a KVM VPS or dedicated server."
  RC=0
  try_step "Installing LXC/KVM packages" incus_packages
  if (( RC == 0 )); then try_step "Creating disk pool (can take a while)" storage; fi
  if (( RC == 0 )); then try_step "Setting up LXC/KVM engine" incus_setup; fi
  if (( RC == 0 )) && ! has_vps; then try_step "Testing a real container" probe; fi
  if (( RC != 0 )); then
    if ! has_vps; then step "Cleaning up" drop_incus; fi
    tail -n 25 "$LOG"
    die "LXC/KVM could not be set up on this server. A container VPS usually cannot: use a KVM VPS or dedicated server."
  fi
  step "Enabling Docker and nested support" host_modules
  if (( $(core_count) >= 2 )) && ! in_container; then step "Dedicating host CPU core" isolate_cpu; fi
}

fetch_code() {
  install -d "$APP"
  local f here
  here=$(cd "$(dirname "${BASH_SOURCE[0]:-/nonexistent}")" 2>/dev/null && pwd) || here=""
  for f in bot.py install.sh; do
    # use files lying next to this script, otherwise download from GitHub
    if [[ -n $here && $here != "$APP" && -f $here/bot.py && -f $here/install.sh ]]; then cp "$here/$f" "$APP/$f.new"
    else curl -fsSL "$REPO_RAW/$f" -o "$APP/$f.new"; fi
  done
  python3 -c 'import ast,sys; ast.parse(open(sys.argv[1]).read())' "$APP/bot.py.new"
  bash -n "$APP/install.sh.new"
  mv "$APP/bot.py.new" "$APP/bot.py"
  mv "$APP/install.sh.new" "$APP/install.sh"
  printf '#!/bin/sh\nexec bash %s/install.sh menu\n' "$APP" >/usr/local/bin/alooz
  chmod +x /usr/local/bin/alooz
}

python_env() {
  python3 -m venv "$APP/venv"
  "$APP/venv/bin/pip" install -q --upgrade pip 'discord.py>=2.4,<3'
}

service() {
  cat >/etc/systemd/system/$SVC.service <<EOF
[Unit]
Description=ALOOZ HOSTING Discord bot
After=network-online.target incus.service alooz-pool.service
Wants=network-online.target
[Service]
EnvironmentFile=$CONF
ExecStart=$APP/venv/bin/python $APP/bot.py
Restart=always
RestartSec=5
[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable "$SVC"
  systemctl restart "$SVC"
}

check_online() {
  local i id out
  for i in $(seq 1 45); do
    id=$(systemctl show -p InvocationID --value "$SVC")
    out=$(journalctl "_SYSTEMD_INVOCATION_ID=$id" --no-pager)
    [[ $out == *"online as"* ]] && return 0
    sleep 2
  done
  journalctl -u "$SVC" -n 20 --no-pager
  return 1
}

full_install() {
  : >>"$LOG"
  step "Installing packages" packages
  step "Downloading ALOOZ bot" fetch_code
  setup_backend
  step "Installing Python libraries" python_env
  step "Starting bot" service
  step "Waiting for bot to come online" check_online
}

reset_creds() { configure; step "Restarting bot" service; step "Waiting for bot" check_online; }

bot_status() {
  systemctl status "$SVC" --no-pager || true
  journalctl -u "$SVC" -n 15 --no-pager || true
}

restart_all() {
  if [[ -f /etc/systemd/system/alooz-pool.service ]]; then step "Restarting disk pool" systemctl restart alooz-pool; fi
  step "Restarting VPS engine" systemctl restart incus
  step "Restarting bot" systemctl restart "$SVC"
  step "Waiting for bot" check_online
}

vps_resources() {
  echo -e "${C}--- CPU ---${N}";  lscpu | grep -E '^(CPU\(s\)|Model name|Thread|Core)' ; uptime
  echo -e "${C}--- RAM ---${N}";  free -h
  echo -e "${C}--- Disk ---${N}"; df -h /; vgs "$VG" 2>/dev/null || true
  echo -e "${C}--- VPS list ---${N}"; incus list -c nst4 || true
}

uninstall_all() {
  local a n
  warn "This removes the bot AND DELETES EVERY VPS created by it."
  ask a "Type DELETE to confirm:"
  [[ $a == DELETE ]] || { echo "Cancelled."; return 0; }
  systemctl disable --now "$SVC" 2>/dev/null || true
  if [[ -f $DATA/db.json ]]; then
    for n in $(python3 -c 'import json,sys; print(*json.load(open(sys.argv[1]))["vps"])' "$DATA/db.json"); do
      incus delete "$n" --force 2>/dev/null || true
    done
  fi
  incus profile delete alooz 2>/dev/null || true
  for n in $(incus image list -f csv -c f 2>/dev/null); do incus image delete "$n" || true; done
  incus network delete aloozbr0 2>/dev/null || true
  incus storage delete alooz 2>/dev/null || true
  drop_lvm
  for n in system.slice user.slice init.scope; do systemctl revert "$n" || true; done
  rm -rf /etc/systemd/system/incus.service.d/alooz.conf /etc/systemd/system/$SVC.service \
         /etc/systemd/system/alooz-pool.service /usr/local/bin/alooz "$APP" "$DATA" /etc/alooz \
         /etc/modules-load.d/alooz.conf /etc/modprobe.d/alooz-nested.conf
  systemctl daemon-reload
  systemctl restart incus 2>/dev/null || true
  ok "ALOOZ HOSTING removed."
  exit 0
}

# Run an action without letting a failure close the panel, keeping "set -e" active inside it.
safe() { set +e; ( set -e; "$@" ); RC=$?; set -e; }

update_all() {
  step "Updating system packages" bash -c 'apt-get update && DEBIAN_FRONTEND=noninteractive apt-get upgrade -y'
  full_install
}

panel() {
  local c
  while true; do
    banner
    echo -e "${G}========= ALOOZ HOSTING Management Panel =========${N}
 1. Reset Owner & Bot token
 2. Bot status
 3. Restart full system
 4. Reinstall full system
 5. Uninstall full system
 6. Update full system
 7. VPS resources
 8. Exit"
    ask c "Choose [1-8]:"
    case $c in
      1) safe reset_creds ;;
      2) bot_status ;;
      3) safe restart_all ;;
      4) safe full_install; if (( RC == 0 )); then ok "Reinstalled. VPS data was kept."; fi ;;
      5) uninstall_all ;;
      6) safe update_all; if (( RC == 0 )); then ok "Updated."; fi ;;
      7) vps_resources ;;
      8) echo "Bye! Run 'alooz' to open this panel again."; exit 0 ;;
      *) warn "Choose 1-8." ;;
    esac
    ask c "Press Enter to continue..."
  done
}

main() {
  [[ ${1:-} == menu ]] && { [[ $EUID -eq 0 ]] || die "Run: sudo alooz"; panel; }
  banner
  preflight
  command -v curl >/dev/null && command -v python3 >/dev/null || { apt-get update -qq; apt-get install -y -qq curl python3; }
  [[ -f $CONF ]] || configure
  full_install
  ok "Installation complete."
  sleep 2
  panel
}

main "$@"
