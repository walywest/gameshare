#!/usr/bin/env bash
# run.sh [<stick address>]: on the homelab, as root. Moves the PC from Windows to CachyOS
# through the PC stick (nodes/pc-stick.nix), which it drives over SSH. watch.sh starts it
# when the stick comes up and $D/mode is "armed"; it can also be run by hand.
#
# Install (the stick is up):
#   preflight   read-only: the stick's id, the one big internal disk (and disk.expect),
#               every essentials item safe (homelab files, phone listing), both games safe,
#               the image's checksum, the password hash. Any failure: nothing is touched,
#               the PC goes back to Windows (one-time BootNext), exit 2.
#   backup      the old GPT and EFI partition image -> $D/backup/
#   wipe        whole disk: p1 ESP 2 GiB, p2 btrfs "cachyos" (subvolumes), p3 btrfs "games"
#               (the last $GAMES_GIB GiB)
#   unpack      system.tar.zst streamed from here, decompressed on the stick; /boot onto the ESP
#   configure   fstab, machine id, user + password hash, pinned host key, mkinitcpio, Limine,
#               UEFI entry "CachyOS" (first, and BootNext)
#   restore     games -> /games, the homelab's essentials -> the user's home, dotfiles
#   reboot      state "installed"
# After the reboot (the installed PC answers with its pinned host key):
#   checks, then the phone's essentials streamed in one by one (resumable), state "done".
#
# State: $D/run.state ("" -> wiping -> installed -> done). Before "installed" a re-run starts
# again from the wipe (only this install is on the disk by then); from "installed" on, the
# disk is never wiped again. Log: $D/run.log. Every path and address can be overridden by
# PC_* variables (see below), which is how nodes/pc/rehearse.sh runs it against QEMU.
set -uo pipefail
export PATH=/run/wrappers/bin:/run/current-system/sw/bin:$PATH

D=${PC_DIR:-/var/lib/homelab-pc}
SHARE=${PC_SHARE:-/home/dumbledoor/gameshare/games}
PCD=${PC_DATA:-$SHARE/.pc}                 # system.tar.zst(.sha256), password.hash
MIG=${PC_MIG:-$SHARE/.migration}           # essentials: manifest.json + the homelab's archives
GAMES=${PC_GAMES:-$PCD/games}              # games: manifest.json + archives
ITEMS=${PC_ITEMS:-$D/items.json}           # the essentials list the copy ran with
GAME_NAMES=${PC_GAME_NAMES:-game-fc27 game-witcher3}
U=${PC_USER:-albus}
WSL_HOME=${PC_WSL_HOME:-/home/albus}       # item roots map: WSL home -> /home/$U
WIN_HOME=${PC_WIN_HOME:-/mnt/c/Users/pc}   #   Windows profile -> /home/$U/Windows, other C:\X -> Windows/C/X
KEY=${PC_KEY:-/root/.ssh/pc-stick}
PORT=${PC_SSH_PORT:-22}
STICK_HK=${PC_STICK_HOSTKEY:-$D/stick_host_key.pub}
MIN_DISK_GB=${PC_MIN_DISK_GB:-500}
GAMES_GIB=${PC_GAMES_GIB:-265}
TIMER=${PC_TIMER-nixos-upgrade.timer}      # paused during the run; empty: none
SKIP_PHONE=${PC_SKIP_PHONE:-0}
PHONE_PRELUDE=${PC_PHONE_PRELUDE:-}        # a file defining RC and REM (tests); default: phones.json
MAC=${PC_MAC:-fc:9d:05:21:89:7c}
KNOWN_IP=${PC_IP:-192.168.1.4}
PC_ADDR=${PC_INSTALLED_ADDR:-}             # the installed PC's address; default: found by MAC
BOOT_WAIT=${PC_BOOT_WAIT_S:-1200}
HOSTNAME_NEW=${PC_HOSTNAME:-pc}
STATE=$D/run.state
LOG=$D/run.log
STICK=${1:-$KNOWN_IP}

log() { echo "$(date '+%F %T') $*" | tee -a "$LOG" >&2; }
die() {
  log "STOP: $1"
  exit "${2:-1}"
}
state() { cat "$STATE" 2>/dev/null || true; }
set_state() {
  echo "$1" >"$STATE.tmp" && mv "$STATE.tmp" "$STATE"
  log "state: ${1:-(none)}"
}
khline() { # <host> <pubkey file>: a known_hosts line for host:$PORT
  local h=$1
  [ "$PORT" = 22 ] || h="[$1]:$PORT"
  echo "$h $(cut -d' ' -f1,2 "$2")"
}
sshx() { # <known_hosts> <host> <command...>
  local kh=$1 host=$2
  shift 2
  ssh -i "$KEY" -p "$PORT" -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=15 \
    -o ServerAliveCountMax=8 -o StrictHostKeyChecking=yes -o UserKnownHostsFile="$kh" \
    -o LogLevel=ERROR "root@$host" "$@"
}
on() { sshx "$D/kh.stick" "$STICK" "$@"; }  # the stick
onpc() { sshx "$D/kh.pc" "$PC_ADDR" "$@"; } # the installed PC
q() { printf %q "$1"; }

phone_env() { # sets RC (rclone) and REM (the phone's folder); call in a subshell
  if [ -n "$PHONE_PRELUDE" ]; then
    # shellcheck disable=SC1090
    . "$PHONE_PRELUDE"
    return
  fi
  RC=$SHARE/.nodes/roots/pc-prefetch/bin/rclone
  REM=:webdav:internal/migration
  eval "$(python3 - "$SHARE/.nodes/phones.json" "${PC_PHONE:-phone1}" <<'PY'
import json, shlex, sys
d = json.load(open(sys.argv[1]))
r = [p for p in d.values() if p.get("name") == sys.argv[2]][0]
print("export RCLONE_WEBDAV_URL=%s RCLONE_WEBDAV_BEARER_TOKEN=%s"
      % (shlex.quote("http://%s:%d/" % (r["ip"], r["port"])), shlex.quote(r["token"])))
PY
  )"
  export RCLONE_WEBDAV_VENDOR=other RCLONE_CONFIG=/nonexistent
}

# plan: what to restore, one line per item: store<TAB>name<TAB>file<TAB>sha256<TAB>dest.
# Problems go to stderr, and the exit status says whether everything is safe.
plan() {
  python3 - "$ITEMS" "$MIG/manifest.json" "$GAMES/manifest.json" "$MIG" "$GAMES" "$GAME_NAMES" \
    "$U" "$WSL_HOME" "$WIN_HOME" "$D/phone.ls.json" "$SKIP_PHONE" <<'PY'
import json, os, sys
items_f, mig_f, games_f, mig, gdir, gnames, user, wsl, win, phone_ls, skip_phone = sys.argv[1:12]
probs = []
def load(f):
    try:
        return json.load(open(f))["items"]
    except Exception as e:
        probs.append(f"can't read {f}: {e}")
        return {}
try:
    names = [i["name"] for i in json.load(open(items_f))]
except Exception as e:
    names = []
    probs.append(f"can't read the essentials list {items_f}: {e}")
ess, games = load(mig_f), load(games_f)
phone = {}
if skip_phone != "1":
    try:
        phone = {e["Name"]: e["Size"] for e in json.load(open(phone_ls))}
    except Exception as e:
        probs.append(f"can't list the phone: {e}")
def dest(root):
    home = f"/home/{user}"
    if root == wsl or root.startswith(wsl + "/"):
        return home + root[len(wsl):]
    if root == win or root.startswith(win + "/"):
        return home + "/Windows" + root[len(win):]
    if root.startswith("/mnt/c/"):
        return home + "/Windows/C/" + root[len("/mnt/c/"):]
    return home + "/Restored" + root
out = []
for n in names:
    e = ess.get(n)
    if not e:
        probs.append(f"essentials: {n} is not safe yet")
        continue
    if e["store"] == "homelab":
        p = os.path.join(mig, e["file"])
        if not os.path.isfile(p) or os.path.getsize(p) != e["packed"]:
            probs.append(f"essentials: {n}: {p} is missing or not its size")
    elif skip_phone == "1":
        continue
    elif phone.get(e["file"]) != e["packed"]:
        probs.append(f"essentials: {n}: not on the phone at its size ({phone.get(e['file'])} != {e['packed']})")
    out.append((e["store"], n, e["file"], e["sha256"], dest(e["root"])))
for n in gnames.split():
    e = games.get(n)
    if not e:
        probs.append(f"games: {n} is not safe yet")
        continue
    p = os.path.join(gdir, e["file"])
    if not os.path.isfile(p) or os.path.getsize(p) != e["packed"]:
        probs.append(f"games: {n}: {p} is missing or not its size")
    out.append(("games", n, e["file"], e["sha256"], "/games"))
for line in out:
    print("\t".join(line))
for p in probs:
    print(p, file=sys.stderr)
sys.exit(1 if probs else 0)
PY
}

# extract <runner> <dest dir> <sha256>: the archive on stdin is decompressed and unpacked on
# the target and its tar stream hashed there; ok only if the hash is the one the copy made.
extract() {
  local runner=$1 dest=$2 want=$3 got
  got=$($runner "d=$(q "$dest"); mkdir -p \"\$d\" && f=\$(mktemp -u) && mkfifo \$f &&
    { sha256sum <\$f | cut -c1-64 >\$f.sha & } &&
    zstd -dcqf | tee \$f | tar -C \"\$d\" --no-same-owner --warning=no-unknown-keyword -xpf -; rc=\$?; wait;
    echo \"\$rc \$(cat \$f.sha)\"; rm -f \$f \$f.sha" | tail -1)
  if [ "${got%% *}" != 0 ] || [ "${got#* }" != "$want" ]; then
    log "  unpacked with '$got', wanted '0 $want'"
    return 1
  fi
}

restore_one() { # <runner> <prefix> <store> <name> <file> <sha> <dest>
  local runner=$1 prefix=$2 store=$3 name=$4 file=$5 sha=$6 dest=$7 try
  for try in 1 2 3; do
    log "restore $name ($store) -> $dest, try $try"
    case $store in
    homelab) extract "$runner" "$prefix$dest" "$sha" <"$MIG/$file" && return 0 ;;
    games) extract "$runner" "$prefix$dest" "$sha" <"$GAMES/$file" && return 0 ;;
    phone) (phone_env && "$RC" cat "$REM/$file") | extract "$runner" "$prefix$dest" "$sha" && return 0 ;;
    esac
    sleep 20
  done
  return 1
}

boot_entry() { # <runner>: the UEFI entry number of "CachyOS"
  $1 efibootmgr 2>/dev/null | awk '/^Boot[0-9A-Fa-f]{4}\*? CachyOS/ {print substr($1, 5, 4); exit}'
}

find_pc() {
  if [ -n "${PC_INSTALLED_ADDR:-}" ]; then
    echo "$PC_INSTALLED_ADDR"
    return
  fi
  ping -c1 -W1 "$KNOWN_IP" >/dev/null 2>&1
  local ip
  ip=$(ip neigh | awk -v m="$MAC" 'tolower($5) == m {print $1; exit}')
  echo "${ip:-$KNOWN_IP}"
}

# ── the install ──────────────────────────────────────────────────────────────────────
do_install() {
  khline "$STICK" "$STICK_HK" >"$D/kh.stick"
  local id
  id=$(on cat /etc/pc-stick-id 2>/dev/null) || die "the stick doesn't answer at $STICK:$PORT"
  [ "$id" = "$(cat "$D/stick-id")" ] || die "the machine at $STICK is not the PC stick ($id)"
  local st
  st=$(state)
  log "install starts (state: ${st:-none}, stick $STICK)"
  on 'echo 0 > /sys/devices/system/cpu/cpufreq/boost; for f in /sys/devices/system/cpu/cpufreq/policy*/boost; do echo 0 > $f; done; true' 2>/dev/null

  # preflight (read-only)
  local bad=0 disks disk model_serial
  disks=$(on lsblk -J -dbpo NAME,SIZE,TYPE,TRAN,MODEL,SERIAL | python3 -c "
import json, sys
m = int(sys.argv[1]) * 10**9
for d in json.load(sys.stdin)['blockdevices']:
    if d['type'] == 'disk' and (d.get('tran') or '') != 'usb' and int(d['size']) >= m \
       and not d['name'].startswith(('/dev/zram', '/dev/loop', '/dev/sr')):
        print('%s|%s|%s|%s' % (d['name'], (d.get('model') or '').strip(), (d.get('serial') or '').strip(), d['size']))
" "$MIN_DISK_GB")
  if [ "$(printf '%s\n' "$disks" | grep -c .)" != 1 ]; then
    log "preflight: want exactly one internal disk of $MIN_DISK_GB GB or more, found: ${disks:-none}"
    bad=1
  fi
  disk=${disks%%|*}
  model_serial=$(echo "$disks" | cut -d'|' -f2,3)
  if [ -f "$D/disk.expect" ] && [ "$model_serial" != "$(cat "$D/disk.expect")" ]; then
    log "preflight: the disk is '$model_serial', disk.expect says '$(cat "$D/disk.expect")'"
    bad=1
  fi
  case $st in
  wiping) if [ "$model_serial" != "$(cat "$D/disk.seen" 2>/dev/null)" ]; then
    log "preflight: resuming, but the disk is '$model_serial', not '$(cat "$D/disk.seen" 2>/dev/null)'"
    bad=1
  fi ;;
  esac
  rm -f "$D/phone.ls.json"
  if [ "$SKIP_PHONE" != 1 ]; then
    (phone_env && "$RC" lsjson "$REM") >"$D/phone.ls.json" 2>>"$LOG" || log "preflight: can't list the phone"
  fi
  plan >"$D/plan.tsv" 2>"$D/plan.problems" || {
    sed 's/^/preflight: /' "$D/plan.problems" | while read -r l; do log "$l"; done
    bad=1
  }
  if ! (cd "$PCD" && sha256sum -c --quiet system.tar.zst.sha256) >/dev/null 2>&1; then
    log "preflight: system.tar.zst doesn't match its checksum"
    bad=1
  fi
  case $(head -c 3 "$PCD/password.hash" 2>/dev/null) in
  '$6$' | '$y$') ;;
  *)
    log "preflight: no password hash in $PCD/password.hash"
    bad=1
    ;;
  esac
  if [ "$bad" != 0 ]; then
    if [ "$st" != wiping ]; then
      local w
      w=$(on efibootmgr 2>/dev/null | awk '/Windows Boot Manager/ {print substr($1, 5, 4); exit}')
      if [ -n "$w" ]; then
        on "efibootmgr -q -n $w && (sleep 2; systemctl reboot) >/dev/null 2>&1 &"
        log "nothing touched; the PC goes back to Windows (Boot$w, once)"
      fi
    fi
    die "preflight failed (see above)" 2
  fi
  echo "$model_serial" >"$D/disk.seen"
  log "preflight ok: $disk ($model_serial), $(grep -c . "$D/plan.tsv") items to restore"

  # backup, only while Windows is still there
  if [ "$st" != wiping ]; then
    local ts esp
    ts=$(date +%Y%m%d-%H%M%S)
    mkdir -p "$D/backup"
    on "sgdisk --backup=/tmp/gpt.bin $disk >/dev/null && cat /tmp/gpt.bin" >"$D/backup/gpt-$ts.bin" ||
      die "couldn't back up the partition table"
    esp=$(on lsblk -lnpo NAME,PARTTYPE "$disk" | awk 'tolower($2) == "c12a7328-f81f-11d2-ba4b-00a0c93ec93b" {print $1; exit}')
    if [ -n "$esp" ]; then
      on "zstd -q -T0 -3 -c < $esp" >"$D/backup/esp-$ts.img.zst" || die "couldn't back up the EFI partition"
    fi
    log "backed up: $D/backup/gpt-$ts.bin${esp:+, esp-$ts.img.zst}"
  fi

  # wipe and make the new disk (from here on, a re-run starts again here)
  set_state wiping
  : >"$D/run.restored"
  on bash -s -- "$disk" "$GAMES_GIB" >>"$LOG" 2>&1 <<'EOF' || die "the wipe failed"
set -eux
DISK=$1 GG=$2
p() { case $DISK in *[0-9]) echo "${DISK}p$1" ;; *) echo "$DISK$1" ;; esac; }
# Everything this install mounts lives under a private /mnt: nothing propagates into the
# services' own mount namespaces, where a copy would keep the disk busy for a re-run.
if [ "$(findmnt -no FSTYPE /mnt 2>/dev/null)" != tmpfs ]; then
  mount -t tmpfs -o mode=755,size=16m pcmnt /mnt
  mount --make-private /mnt
fi
umount -R /mnt/pc 2>/dev/null || true
for m in $(lsblk -lnpo MOUNTPOINT "$DISK" | grep . || true); do umount -R "$m"; done
swapoff -a || true
for part in $(lsblk -lnpo NAME "$DISK" | tail -n +2); do wipefs -aq "$part" || true; done
sgdisk --zap-all "$DISK" >/dev/null
wipefs -aq "$DISK"
sgdisk -n1:1M:+2G -t1:ef00 -c1:EFI -n2:0:-${GG}G -t2:8304 -c2:cachyos -n3:0:0 -t3:8300 -c3:games "$DISK" >/dev/null
partprobe "$DISK" || true
udevadm settle
sleep 2
mkfs.fat -F32 -n EFI "$(p 1)" >/dev/null
mkfs.btrfs -fq -L cachyos "$(p 2)"
mkfs.btrfs -fq -L games "$(p 3)"
mkdir -p /mnt/top
mount "$(p 2)" /mnt/top
for s in @ @home @root @srv @cache @tmp @log; do btrfs -q subvolume create "/mnt/top/$s"; done
umount /mnt/top
O=noatime,compress=zstd:1
mkdir -p /mnt/pc
mount -o "$O,subvol=@" "$(p 2)" /mnt/pc
mkdir -p /mnt/pc/home /mnt/pc/root /mnt/pc/srv /mnt/pc/var/cache /mnt/pc/var/tmp /mnt/pc/var/log /mnt/pc/games /mnt/pc/boot
mount -o "$O,subvol=@home" "$(p 2)" /mnt/pc/home
mount -o "$O,subvol=@root" "$(p 2)" /mnt/pc/root
mount -o "$O,subvol=@srv" "$(p 2)" /mnt/pc/srv
mount -o "$O,subvol=@cache" "$(p 2)" /mnt/pc/var/cache
mount -o "$O,subvol=@tmp" "$(p 2)" /mnt/pc/var/tmp
mount -o "$O,subvol=@log" "$(p 2)" /mnt/pc/var/log
mount -o "$O" "$(p 3)" /mnt/pc/games
EOF
  log "wiped: ESP 2 GiB, cachyos, games ${GAMES_GIB} GiB"

  log "unpacking the system ($(du -h "$PCD/system.tar.zst" | cut -f1))"
  on "zstd -dcq | tar -C /mnt/pc --numeric-owner --xattrs --xattrs-include='*' --acls -xpf -" \
    <"$PCD/system.tar.zst" >>"$LOG" 2>&1 || die "unpacking the system failed"

  [ -f "$D/pc_host_key" ] || ssh-keygen -q -t ed25519 -N '' -C "$HOSTNAME_NEW" -f "$D/pc_host_key"
  on "umask 077; cat > /tmp/pc_host_key" <"$D/pc_host_key" || die "couldn't send the host key"
  on "cat > /tmp/pc_host_key.pub" <"$D/pc_host_key.pub"
  { printf '%s:' "$U"; tr -d '\n' <"$PCD/password.hash"; echo; } | on "umask 077; cat > /tmp/pc_pw"

  on bash -s -- "$disk" "$U" "$HOSTNAME_NEW" >>"$LOG" 2>&1 <<'EOF' || die "configuring the system failed"
set -eux
DISK=$1 U=$2 H=$3
p() { case $DISK in *[0-9]) echo "${DISK}p$1" ;; *) echo "$DISK$1" ;; esac; }
R=/mnt/pc
# the image's /boot onto the ESP (vfat: plain copies)
mkdir -p /mnt/esp
mount "$(p 1)" /mnt/esp
cp -r "$R/boot/." /mnt/esp/
rm -rf "${R:?}/boot/"*
umount /mnt/esp
mount -o umask=0077 "$(p 1)" "$R/boot"
uuid() { blkid -s UUID -o value "$1"; }
RU=$(uuid "$(p 2)") EU=$(uuid "$(p 1)") GU=$(uuid "$(p 3)")
O=rw,noatime,compress=zstd:1
cat > "$R/etc/fstab" <<FSTAB
# <device> <dir> <type> <options> <dump> <fsck>
UUID=$RU  /           btrfs  $O,subvol=/@       0 0
UUID=$RU  /home       btrfs  $O,subvol=/@home   0 0
UUID=$RU  /root       btrfs  $O,subvol=/@root   0 0
UUID=$RU  /srv        btrfs  $O,subvol=/@srv    0 0
UUID=$RU  /var/cache  btrfs  $O,subvol=/@cache  0 0
UUID=$RU  /var/tmp    btrfs  $O,subvol=/@tmp    0 0
UUID=$RU  /var/log    btrfs  $O,subvol=/@log    0 0
UUID=$EU  /boot       vfat   rw,noatime,umask=0077  0 2
UUID=$GU  /games      btrfs  $O                 0 0
FSTAB
tr -d - < /proc/sys/kernel/random/uuid > "$R/etc/machine-id"
echo "$H" > "$R/etc/hostname"
printf '127.0.0.1 localhost\n::1 localhost\n127.0.1.1 %s.localdomain %s\n' "$H" "$H" > "$R/etc/hosts"
install -m 600 /tmp/pc_host_key "$R/etc/ssh/ssh_host_ed25519_key"
install -m 644 /tmp/pc_host_key.pub "$R/etc/ssh/ssh_host_ed25519_key.pub"
# the API filesystems, as arch-chroot mounts them (no rbind: its copies outlive umount)
mkdir -p "$R/proc" "$R/sys" "$R/dev" "$R/run" "$R/tmp"
mount -t proc proc "$R/proc"
mount -t sysfs sys "$R/sys"
mount --bind /dev "$R/dev"
mkdir -p "$R/dev/pts" "$R/dev/shm"
mount -t devpts devpts "$R/dev/pts" -o mode=0620,gid=5,nosuid,noexec
mount -t tmpfs shm "$R/dev/shm" -o mode=1777,nosuid,nodev
mount -t tmpfs run "$R/run" -o mode=0755,nosuid,nodev
mount -t tmpfs tmp "$R/tmp" -o mode=1777,nosuid,nodev
# chroot with the system's own PATH (the stick's points into /nix)
ch() { chroot "$R" /usr/bin/env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/bin HOME=/root LANG=C.UTF-8 "$@"; }
ch id "$U" >/dev/null 2>&1 || ch useradd -m -G wheel -s /bin/bash "$U"
ch chpasswd -e < /tmp/pc_pw
rm -f /tmp/pc_pw
ch mkinitcpio -P > /tmp/mkinitcpio.log 2>&1 || { tail -30 /tmp/mkinitcpio.log; exit 1; }
# the sched-ext scheduler (this scx-scheds ships scx.service with /etc/default/scx)
if [ -f "$R/usr/lib/systemd/system/scx.service" ]; then systemctl --root="$R" enable scx.service; fi
ls "$R/boot"
# Limine, where the UEFI entry and the fallback path both find it and its config
mkdir -p "$R/boot/EFI/BOOT" "$R/boot/EFI/limine"
cp "$R/usr/share/limine/BOOTX64.EFI" "$R/boot/EFI/BOOT/BOOTX64.EFI"
cp "$R/usr/share/limine/BOOTX64.EFI" "$R/boot/EFI/limine/BOOTX64.EFI"
CMD="root=UUID=$RU rootflags=subvol=@ rw quiet nowatchdog nvidia_drm.modeset=1"
{
  echo "timeout: 3"
  echo
  echo "/CachyOS"
  echo "    protocol: linux"
  echo "    path: boot():/vmlinuz-linux-cachyos"
  echo "    cmdline: $CMD"
  echo "    module_path: boot():/initramfs-linux-cachyos.img"
  if [ -f "$R/boot/initramfs-linux-cachyos-fallback.img" ]; then
    echo
    echo "/CachyOS (fallback initramfs)"
    echo "    protocol: linux"
    echo "    path: boot():/vmlinuz-linux-cachyos"
    echo "    cmdline: $CMD"
    echo "    module_path: boot():/initramfs-linux-cachyos-fallback.img"
  fi
} > /tmp/limine.conf
cp /tmp/limine.conf "$R/boot/EFI/limine/limine.conf"
cp /tmp/limine.conf "$R/boot/EFI/BOOT/limine.conf"
cp /tmp/limine.conf "$R/boot/limine.conf"
for b in $(efibootmgr | awk '/^Boot[0-9A-Fa-f]{4}\*? CachyOS/ {print substr($1, 5, 4)}'); do efibootmgr -q -b "$b" -B; done
efibootmgr -q -c -d "$DISK" -p 1 -L CachyOS -l '\EFI\limine\BOOTX64.EFI'
efibootmgr
EOF
  log "system configured (user $U, Limine, UEFI entry CachyOS)"

  # restore what's on the homelab: games and the small essentials
  local store name file sha dest
  while IFS=$'\t' read -r store name file sha dest; do
    [ "$store" = phone ] && continue
    restore_one on /mnt/pc "$store" "$name" "$file" "$sha" "$dest" </dev/null ||
      die "restoring $name failed 3 times"
    echo "$name" >>"$D/run.restored"
  done <"$D/plan.tsv"
  if [ -d "$D/dotfiles" ]; then
    tar -C "$D/dotfiles" -cf - . | on "tar -C /mnt/pc/home/$U --no-same-owner -xf -" || die "dotfiles failed"
    log "dotfiles in place"
  fi
  on "chroot /mnt/pc /usr/bin/chown -R $U:$U /home/$U /games" || die "chown failed"

  local e
  e=$(boot_entry on)
  [ -n "$e" ] || die "no CachyOS boot entry"
  on "sync; umount -R /mnt/pc" >>"$LOG" 2>&1 || on "sync; umount -lR /mnt/pc" >>"$LOG" 2>&1
  set_state installed
  on "efibootmgr -q -n $e && (sleep 2; systemctl reboot) >/dev/null 2>&1 &"
  log "installed; the PC reboots into CachyOS (Boot$e)"
  sleep 30
}

# ── after the first boot ─────────────────────────────────────────────────────────────
finish() {
  local t0=$SECONDS stick_boots=0
  khline "$STICK" "$STICK_HK" >"$D/kh.stick"
  log "waiting for the installed PC (up to $((BOOT_WAIT / 60)) min)"
  while true; do
    PC_ADDR=$(find_pc)
    khline "$PC_ADDR" "$D/pc_host_key.pub" >"$D/kh.pc"
    if onpc true 2>/dev/null; then break; fi
    # the stick came up instead (it's first in the boot order): boot the disk, once more
    STICK=$PC_ADDR
    khline "$STICK" "$STICK_HK" >"$D/kh.stick"
    if [ "$(on cat /etc/pc-stick-id 2>/dev/null)" = "$(cat "$D/stick-id")" ]; then
      stick_boots=$((stick_boots + 1))
      [ "$stick_boots" -le 3 ] || die "the PC keeps booting the stick, not CachyOS"
      local e
      e=$(boot_entry on)
      if [ -z "$e" ]; then
        # some firmware drops entries it didn't make: make it again on the disk whose
        # first partition is our ESP (partlabel EFI, with Limine on it)
        on 'esp=$(readlink -f /dev/disk/by-partlabel/EFI); d=/dev/$(lsblk -no PKNAME "$esp" | head -1)
          [ -b "$d" ] && efibootmgr -q -c -d "$d" -p 1 -L CachyOS -l "\EFI\limine\BOOTX64.EFI"' ||
          log "couldn't make the CachyOS boot entry again"
        e=$(boot_entry on)
        [ -n "$e" ] && log "the CachyOS boot entry was gone; made it again (Boot$e)"
      fi
      [ -n "$e" ] || die "the stick is up but there is no CachyOS boot entry"
      on "efibootmgr -q -n $e && (sleep 2; systemctl reboot) >/dev/null 2>&1 &"
      log "the stick came up again; BootNext CachyOS (Boot$e) and reboot"
      sleep 60
    fi
    [ $((SECONDS - t0)) -lt "$BOOT_WAIT" ] || die "the installed PC didn't come up"
    sleep 10
  done
  log "the installed PC answers at $PC_ADDR"
  onpc 'echo "kernel: $(uname -r)"; echo "system: $(systemctl is-system-running)";
    systemctl --failed --no-legend; nvidia-smi -L 2>&1 | head -3; findmnt -no SOURCE,TARGET /games' 2>&1 |
    while read -r l; do log "  $l"; done

  local store name file sha dest left=0
  while IFS=$'\t' read -r store name file sha dest; do
    [ "$store" = phone ] || continue
    grep -qxF "$name" "$D/run.restored" 2>/dev/null && continue
    if restore_one onpc "" "$store" "$name" "$file" "$sha" "$dest" </dev/null; then
      echo "$name" >>"$D/run.restored"
    else
      log "restoring $name failed; a later run tries again"
      left=$((left + 1))
    fi
  done <"$D/plan.tsv"
  # the dotfiles win over anything restored (Hyprland reads only its own files)
  if [ -d "$D/dotfiles" ]; then
    tar -C "$D/dotfiles" -cf - . | onpc "tar -C /home/$U --no-same-owner -xf -" || log "dotfiles failed"
  fi
  # Firefox: the Windows profile becomes the Linux one (history, open tabs, passwords,
  # cookies: Firefox's own encryption, not Windows'). Linux Firefox would otherwise make a
  # new profile, so the one Windows used last is marked default and legacy profiles are on.
  onpc "python3 - $U" <<'PY' || log "firefox profile failed"
import configparser, os, shutil, sys
u = sys.argv[1]
src = f"/home/{u}/Windows/AppData/Roaming/Mozilla/Firefox"
dst = f"/home/{u}/.mozilla/firefox"
if not os.path.isfile(f"{src}/profiles.ini") or os.path.exists(f"{dst}/profiles.ini"):
    sys.exit(0)
os.makedirs(os.path.dirname(dst), exist_ok=True)
shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True)
c = configparser.RawConfigParser()
c.optionxform = str
c.read(f"{dst}/profiles.ini")
used = next((c[s]["Default"] for s in c.sections() if s.startswith("Install") and "Default" in c[s]), None)
for s in c.sections():
    if s.startswith("Profile"):
        c[s].pop("Default", None)
        if c[s].get("Path") == used or (used is None and s == "Profile0"):
            c[s]["Default"] = "1"
with open(f"{dst}/profiles.ini", "w") as f:
    c.write(f, space_around_delimiters=False)
env = open("/etc/environment").read() if os.path.exists("/etc/environment") else ""
if "MOZ_LEGACY_PROFILES" not in env:
    open("/etc/environment", "a").write("MOZ_LEGACY_PROFILES=1\n")
print("firefox profile:", used or "Profile0")
PY
  # Chrome: the Windows profiles go where Linux Chrome looks. History, bookmarks, open tabs and
  # extensions carry over; passwords and cookies are locked to Windows (DPAPI) and come back
  # through Chrome's sync once the owner signs in.
  onpc "src='/home/$U/Windows/AppData/Local/Google/Chrome/User Data'; dst=/home/$U/.config/google-chrome
    if [ -f \"\$src/Local State\" ] && [ ! -e \"\$dst\" ]; then mkdir -p /home/$U/.config && cp -a \"\$src\" \"\$dst\" && echo 'chrome profiles in place'; fi" ||
    log "chrome profiles failed"
  onpc "chown -R $U:$U /home/$U" || log "chown of /home/$U failed"
  [ "$left" = 0 ] || die "$left items are still on the phone only"
  set_state done
  log "all restored"
}

# (tests) PC_SOURCE_ONLY=1: define the functions only
if [ "${PC_SOURCE_ONLY:-}" = 1 ]; then return 0 2>/dev/null || exit 0; fi
mkdir -p "$D"
exec 9>"$D/run.lock"
flock -n 9 || die "another run.sh is running"
if [ -n "$TIMER" ]; then
  if systemctl stop "$TIMER" 2>/dev/null; then
    log "paused $TIMER for the run"
    trap 'systemctl start "$TIMER" 2>/dev/null' EXIT
  fi
fi
case $(state) in
"" | wiping) do_install && finish ;;
installed) finish ;;
done) log "already done" ;;
*) die "unknown state $(state)" ;;
esac
