#!/usr/bin/env bash
# On the homelab, as root: waits for the PC stick (nodes/pc-stick.nix) to come up on
# the PC, recognises it by its pinned host key and id, saves what it sees of the PC,
# and then:
#   mode "probe" (default): sends the PC straight back to Windows (a one-time
#     BootNext to Windows Boot Manager), so a boot of the stick is harmless;
#   mode "armed": runs run.sh, which moves the PC to CachyOS (state in $D/run.state;
#     after 3 failed runs it stops until $D/run.fails is removed).
# Once CachyOS is installed, a stick left in is sent on to the disk (BootNext CachyOS).
# The mode is the file $D/mode. Log: $D/watch.log.
set -u
D=${PC_DIR:-/var/lib/homelab-pc}
MAC=${PC_MAC:-fc:9d:05:21:89:7c}
KNOWN_IP=${PC_IP:-192.168.1.4}
KEY=/root/.ssh/pc-stick
ID=$(cat "$D/stick-id")
HOSTKEY=$(cut -d' ' -f1,2 "$D/stick_host_key.pub")

log() { echo "$(date '+%F %T') $*" | tee -a "$D/watch.log"; }
on() { # on <ip> <command...>: SSH to the stick, only if it shows the pinned host key
  local ip=$1
  shift
  echo "$ip $HOSTKEY" >"$D/known_hosts.$ip"
  ssh -i "$KEY" -o BatchMode=yes -o ConnectTimeout=5 -o ServerAliveInterval=15 -o ServerAliveCountMax=8 \
    -o StrictHostKeyChecking=yes -o UserKnownHostsFile="$D/known_hosts.$ip" "root@$ip" "$@"
}
find_ip() {
  ping -c1 -W1 "$KNOWN_IP" >/dev/null 2>&1
  local ip
  ip=$(ip neigh | awk -v m="$MAC" 'tolower($5) == m {print $1; exit}')
  if [ -z "$ip" ] && [ $((SECONDS - ${last_sweep:-0})) -gt 60 ]; then
    last_sweep=$SECONDS
    for i in $(seq 1 254); do ping -c1 -W1 "192.168.1.$i" >/dev/null 2>&1 & done
    wait
    ip=$(ip neigh | awk -v m="$MAC" 'tolower($5) == m {print $1; exit}')
  fi
  echo "${ip:-$KNOWN_IP}"
}

log "watching for the PC stick (mode $(cat "$D/mode" 2>/dev/null || echo probe))"
while true; do
  mode=$(cat "$D/mode" 2>/dev/null || echo probe)
  run_state=$(cat "$D/run.state" 2>/dev/null || true)
  # installed but not finished (the homelab restarted mid-way, or the phone was away):
  # run.sh carries on with the installed PC
  if [ "$mode" = armed ] && [ "$run_state" = installed ] && [ -f "$D/run.sh" ]; then
    log "the install is done but not finished: run.sh carries on"
    bash "$D/run.sh" >>"$D/run.out" 2>&1
    log "run.sh ended with $?"
    sleep 300
    continue
  fi
  ip=$(find_ip)
  if id=$(on "$ip" cat /etc/pc-stick-id 2>/dev/null) && [ "$id" = "$ID" ]; then
    log "the stick is up at $ip (mode $mode, run state ${run_state:-none})"
    if [ "$run_state" = installed ] || [ "$run_state" = done ]; then
      # CachyOS is installed and the stick was left in: boot the disk, once
      e=$(on "$ip" efibootmgr | awk '/^Boot[0-9A-Fa-f]{4}\*? CachyOS/ {print substr($1, 5, 4); exit}')
      if [ -n "$e" ]; then
        on "$ip" "efibootmgr -q -n $e && (sleep 2; systemctl reboot) >/dev/null 2>&1 &"
        log "CachyOS is installed: sent the PC to it (Boot$e, once)"
      else
        log "CachyOS is installed but has no boot entry: the stick stays up"
      fi
      sleep 120
      continue
    fi
    f="$D/probe-$(date +%Y%m%d-%H%M%S).txt"
    on "$ip" 'uname -a; echo; ls /sys/firmware/efi >/dev/null 2>&1 && echo "booted: UEFI"
      sb=$(od -An -t u1 /sys/firmware/efi/efivars/SecureBoot-* 2>/dev/null | awk "{print \$NF}"); echo "secure boot: ${sb:-unknown}"
      echo; efibootmgr -v; echo; lsblk -o NAME,SIZE,TYPE,FSTYPE,LABEL,MODEL,SERIAL,TRAN; echo
      ip -br addr; ip -br link; echo; for d in /dev/nvme?n1 /dev/sd?; do [ -b "$d" ] && sgdisk -p "$d"; done 2>/dev/null
      echo; free -g; nproc; cat /proc/cpuinfo | grep -m1 "model name"; lspci 2>/dev/null | grep -iE "vga|ethernet|nvme"' >"$f" 2>&1
    log "saved what the stick sees: $f"
    if [ "$mode" = armed ] && [ -f "$D/run.sh" ]; then
      fails=$(cat "$D/run.fails" 2>/dev/null || echo 0)
      if [ "$fails" -ge 3 ]; then
        log "run.sh failed $fails times: not again until $D/run.fails is removed"
        sleep 300
        continue
      fi
      log "armed: run.sh starts"
      bash "$D/run.sh" "$ip" >>"$D/run.out" 2>&1
      rc=$?
      log "run.sh ended with $rc"
      if [ "$rc" != 0 ]; then echo $((fails + 1)) >"$D/run.fails"; fi
      sleep 60
    else
      win=$(on "$ip" efibootmgr | awk '/Windows Boot Manager/ {print substr($1, 5, 4); exit}')
      if [ -n "$win" ]; then
        on "$ip" "efibootmgr -q -n $win && (sleep 2; systemctl reboot) >/dev/null 2>&1 &"
        log "probe done: sent the PC back to Windows (Boot$win, once)"
      else
        log "probe done, but no Windows Boot Manager entry: the stick stays up"
      fi
      sleep 120
    fi
  fi
  sleep 10
done
