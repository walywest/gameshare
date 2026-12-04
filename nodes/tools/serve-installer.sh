#!/usr/bin/env bash
# On a follower, as root: share a rarview folder read-only over SMB to ONE
# machine, for as long as an install takes. Nothing persistent: the config,
# the password database and the firewall rule live in /run and go at reboot.
#
#   serve-installer.sh start <folder> <share name> <client ip> <password file>
#   serve-installer.sh stop  <client ip>
#   serve-installer.sh status
#
# The Samba user is dumbledoor with a password used only here (from the file,
# never printed). smbd runs as the transient unit homelab-installer-smb.
set -euo pipefail
export PATH=/run/current-system/sw/bin:$PATH
SAMBA=${SAMBA:-$(ls -d /nix/store/*-samba-4.25.1 | head -1)}
D=/run/homelab-installer-smb
UNIT=homelab-installer-smb
USER_=dumbledoor

rule() { # rule <-I|-D> <ip>
  iptables "$1" nixos-fw -s "$2" -p tcp --dport 445 -j nixos-fw-accept
}

case ${1:-} in
start)
  folder=$2 share=$3 client=$4 passfile=$5
  [ -d "$folder" ] || { echo "no folder $folder" >&2; exit 1; }
  ip=$(ip -4 -o route get "$client" | sed -n 's/.* src \([0-9.]*\).*/\1/p')
  mkdir -p "$D"/{private,lock,state,cache,pid,ncalrpc,binddns}
  chmod 700 "$D" "$D/private"
  cat > "$D/smb.conf" <<EOF
[global]
  server role = standalone server
  workgroup = WORKGROUP
  netbios name = $(hostname | tr a-z A-Z)
  interfaces = $ip
  bind interfaces only = yes
  smb ports = 445
  disable netbios = yes
  hosts allow = $client
  hosts deny = 0.0.0.0/0
  server min protocol = SMB3
  server signing = mandatory
  map to guest = never
  restrict anonymous = 2
  passdb backend = tdbsam:$D/private/passdb.tdb
  private dir = $D/private
  lock directory = $D/lock
  state directory = $D/state
  cache directory = $D/cache
  pid directory = $D/pid
  ncalrpc dir = $D/ncalrpc
  binddns dir = $D/binddns
  load printers = no
  printing = bsd
  printcap name = /dev/null
  disable spoolss = yes
  unix extensions = no
  log level = 1

[$share]
  path = $folder
  read only = yes
  # the view's files are r--r--r--; without this Windows may not run setup.exe from it
  acl allow execute always = yes
  valid users = $USER_
  browseable = yes
EOF
  p=$(cat "$passfile")
  printf '%s\n%s\n' "$p" "$p" | "$SAMBA/bin/smbpasswd" -c "$D/smb.conf" -s -a "$USER_" >/dev/null
  systemctl reset-failed "$UNIT" 2>/dev/null || true
  systemd-run --unit="$UNIT" -p Type=simple "$SAMBA/bin/smbd" --foreground --no-process-group \
    --debug-stdout --configfile="$D/smb.conf"
  rule -C "$client" 2>/dev/null || rule -I "$client"
  for _ in $(seq 20); do ss -ltn | grep -q "$ip:445 " && break; sleep 0.5; done
  ss -ltn | grep "$ip:445 " && echo "sharing $folder as \\\\$ip\\$share to $client only"
  ;;
stop)
  client=$2
  systemctl stop "$UNIT" 2>/dev/null || true
  while rule -C "$client" 2>/dev/null; do rule -D "$client"; done
  rm -rf "$D"
  echo stopped
  ;;
status)
  systemctl is-active "$UNIT" || true
  iptables -S nixos-fw | grep -- "--dport 445" || echo "no firewall rule"
  ;;
*)
  sed -n '2,12p' "$0"
  exit 2
  ;;
esac
