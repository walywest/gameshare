#!/usr/bin/env bash
# Rehearses nodes/pc/run.sh against QEMU on WSL (never on the homelab, never the real PC).
#   rehearse.sh data      fake archives (games, homelab and phone essentials), manifests,
#                         a fake rclone, the system image copied from the homelab
#   rehearse.sh vm        (re)starts the VM: the PC stick (USB, first in the boot order),
#                         a blank NVMe disk, OVMF; SSH on 127.0.0.1:$PORT
#   rehearse.sh windows   makes the NVMe look like the PC's Windows disk (from the stick)
#   rehearse.sh run       run.sh against the VM, with the fake data
#   rehearse.sh check     on the installed system: what the install should have left
#   rehearse.sh shot F    the VM's screen as F (PPM)
# Everything lives in /var/tmp/pc-rehearsal ($R).
set -euo pipefail
R=${R:-/var/tmp/pc-rehearsal}
HERE=$(cd "$(dirname "$0")" && pwd)
PORT=${PORT:-2222}
KEY=${KEY:-$HOME/.ssh/myhomelab_claude}
ZSTD=${ZSTD:-$(ls -d /nix/store/*-zstd-*-bin/bin 2>/dev/null | head -1)}
export PATH=$ZSTD:$PATH
QEMU=$(readlink -f "$R/nix")/bin/qemu-system-x86_64
OVMF=$(readlink -f "$R/nix-1-fd")/FV
S=$R/share

sshvm() { # <known_hosts|-> <command...>
  local kh=$1
  shift
  if [ "$kh" = - ]; then
    ssh -i "$KEY" -p "$PORT" -o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=no \
      -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR root@127.0.0.1 "$@"
  else
    ssh -i "$KEY" -p "$PORT" -o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=yes \
      -o UserKnownHostsFile="$kh" -o LogLevel=ERROR root@127.0.0.1 "$@"
  fi
}
wait_ssh() {
  local i
  for i in $(seq 1 90); do
    if sshvm - true 2>/dev/null; then return 0; fi
    sleep 5
  done
  echo "no SSH on :$PORT" >&2
  return 1
}

case ${1:-} in
data)
  mkdir -p "$S/.pc/games" "$S/.migration" "$R/phone" "$R/d" "$R/src"
  # fake sources, as the copy saw them
  mkdir -p "$R/src/Games/EA SPORTS FC 27/Data" "$R/src/Games/The Witcher 3 - Remastered/bin/x64" \
    "$R/src/home/.ssh" "$R/src/home/projects/demo" "$R/src/win/Documents/FanControl" "$R/src/win/Videos/Captures"
  head -c 30000000 /dev/urandom >"$R/src/Games/EA SPORTS FC 27/Data/cas_01.cas"
  echo fc27 >"$R/src/Games/EA SPORTS FC 27/FC27.exe"
  head -c 20000000 /dev/urandom >"$R/src/Games/The Witcher 3 - Remastered/content.bundle"
  echo w3 >"$R/src/Games/The Witcher 3 - Remastered/bin/x64/witcher3.exe"
  echo 'alias ll="ls -la"' >"$R/src/home/.bashrc"
  echo 'Host homelab' >"$R/src/home/.ssh/config"
  chmod 600 "$R/src/home/.ssh/config"
  echo demo >"$R/src/home/projects/demo/README"
  echo '{"fans": "quiet"}' >"$R/src/win/Documents/FanControl/pump-and-fans.json"
  head -c 5000000 /dev/urandom >"$R/src/win/Videos/Captures/clip.mp4"
  python3 - "$R" "$S" <<'PY'
import hashlib, io, json, os, subprocess, sys, tarfile
R, S = sys.argv[1:3]
def pack(src_root, paths, out):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.GNU_FORMAT) as t:
        for p in paths:
            t.add(os.path.join(src_root, p), arcname=p)
    raw = buf.getvalue()
    z = subprocess.run(["zstd", "-q", "-3", "-c"], input=raw, capture_output=True, check=True).stdout
    open(out, "wb").write(z)
    return hashlib.sha256(raw).hexdigest(), len(z), len(raw)
def entry(name, store, root, paths, sha, packed, size):
    return {"name": name, "store": store, "root": root, "paths": paths, "exclude": [], "size": size,
            "files": 1, "fingerprint": "x", "sha256": sha, "packed": packed, "sent": size,
            "warnings": [], "at": 0, "file": f"{name}.tar.zst"}
games, ess, items = {}, {}, []
for name, d in (("game-fc27", "EA SPORTS FC 27"), ("game-witcher3", "The Witcher 3 - Remastered")):
    sha, packed, size = pack(f"{R}/src/Games", [d], f"{S}/.pc/games/{name}.tar.zst")
    games[name] = entry(name, "homelab", "/mnt/c/Games", [d], sha, packed, size)
for name, store, root, src, paths in (
        ("wsl-rest", "homelab", "/home/albus", "home", [".bashrc", ".ssh", "projects"]),
        ("win-docs", "homelab", "/mnt/c/Users/pc", "win", ["Documents"]),
        ("win-videos", "phone", "/mnt/c/Users/pc", "win", ["Videos"])):
    out = f"{S}/.migration/{name}.tar.zst" if store == "homelab" else f"{R}/phone/{name}.tar.zst"
    sha, packed, size = pack(f"{R}/src/{src}", paths, out)
    ess[name] = entry(name, store, root, paths, sha, packed, size)
    items.append({"name": name, "store": store, "root": root, "paths": paths})
json.dump({"items": games}, open(f"{S}/.pc/games/manifest.json", "w"))
json.dump({"items": ess}, open(f"{S}/.migration/manifest.json", "w"))
json.dump(items, open(f"{R}/d/items.json", "w"))
PY
  # the phone, as rclone sees it
  cat >"$R/fake-rclone" <<'EOF'
#!/usr/bin/env bash
# fake rclone: lsjson <remote> / cat <remote>/<file>, served from $R/phone
P=$(dirname "$0")/phone
case $1 in
lsjson) python3 -c 'import json,os,sys; p=sys.argv[1]; print(json.dumps([{"Name":n,"Size":os.path.getsize(os.path.join(p,n))} for n in sorted(os.listdir(p))]))' "$P" ;;
cat) cat "$P/${2##*/}" ;;
*) exit 1 ;;
esac
EOF
  chmod +x "$R/fake-rclone"
  printf 'RC=%s\nREM=:fake:migration\n' "$R/fake-rclone" >"$R/phone-prelude"
  openssl passwd -6 rehearsal >"$S/.pc/password.hash"
  if [ ! -f "$S/.pc/system.tar.zst" ]; then
    scp -q homelab:/home/dumbledoor/gameshare/games/.pc/system.tar.zst homelab:/home/dumbledoor/gameshare/games/.pc/system.tar.zst.sha256 "$S/.pc/"
  fi
  (cd "$S/.pc" && sha256sum -c system.tar.zst.sha256)
  echo "data ready in $R"
  ;;
vm)
  pkill -f "qemu-system-x86_64.*pc-rehearsal" 2>/dev/null || true
  sleep 1
  [ -f "$R/disk.raw" ] || truncate -s 200G "$R/disk.raw"
  [ -f "$R/vars.fd" ] || install -m 644 "$OVMF/OVMF_VARS.fd" "$R/vars.fd"
  # NOSTICK=1: the installed disk alone (OVMF rewrites its boot list from QEMU's bootindex
  # and drops entries it didn't make, so with the stick in, the disk never gets its turn)
  stick=(-drive file="$R/pc-stick.iso",if=none,id=stick,format=raw,readonly=on
    -device qemu-xhci -device usb-storage,drive=stick,bootindex=1)
  [ "${NOSTICK:-}" = 1 ] && stick=()
  "$QEMU" -name pc-rehearsal -machine q35,accel=kvm -cpu host -smp 4 -m 4096 \
    -drive if=pflash,format=raw,readonly=on,file="$OVMF/OVMF_CODE.fd" \
    -drive if=pflash,format=raw,file="$R/vars.fd" \
    -drive file="$R/disk.raw",if=none,id=nvm,format=raw \
    -device nvme,serial=REHEARSAL0001,drive=nvm \
    "${stick[@]}" \
    -netdev user,id=n0,hostfwd=tcp:127.0.0.1:$PORT-:22 -device virtio-net-pci,netdev=n0 \
    -vga std -display none -monitor unix:"$R/monitor.sock",server,nowait \
    -serial file:"$R/serial.log" -daemonize -pidfile "$R/qemu.pid"
  echo "VM up (pid $(cat "$R/qemu.pid")); waiting for SSH"
  wait_ssh && sshvm - 'cat /etc/pc-stick-id 2>/dev/null || hostname'
  ;;
windows)
  sshvm - bash -s <<'EOF'
set -eux
DISK=/dev/nvme0n1
umount -R /mnt/pc 2>/dev/null || true
sgdisk --zap-all $DISK >/dev/null
sgdisk -n1:1M:+200M -t1:ef00 -c1:"EFI system partition" -n2:0:+16M -t2:0c01 -c2:"Microsoft reserved partition" \
  -n3:0:-1G -t3:0700 -c3:"Basic data partition" -n4:0:0 -t4:2700 -c4:"Recovery" $DISK >/dev/null
partprobe $DISK; udevadm settle; sleep 1
mkfs.fat -F32 -n SYSTEM ${DISK}p1 >/dev/null
mkntfs -Q -L Windows ${DISK}p3 >/dev/null
mkdir -p /mnt/w /mnt/e
mount ${DISK}p1 /mnt/e
mkdir -p /mnt/e/EFI/Microsoft/Boot
echo fake > /mnt/e/EFI/Microsoft/Boot/bootmgfw.efi
umount /mnt/e
mount -t ntfs-3g ${DISK}p3 /mnt/w
mkdir -p "/mnt/w/Games/EA SPORTS FC 27" /mnt/w/Windows /mnt/w/Users/pc/Documents
head -c 50000000 /dev/urandom > /mnt/w/pagefile.sys
umount /mnt/w
for b in $(efibootmgr | awk '/Windows Boot Manager/ {print substr($1,5,4)}'); do efibootmgr -q -b $b -B; done
efibootmgr -q -c -d $DISK -p 1 -L "Windows Boot Manager" -l '\EFI\Microsoft\Boot\bootmgfw.efi'
efibootmgr
lsblk -o NAME,SIZE,FSTYPE,LABEL,PARTLABEL $DISK
EOF
  ;;
run)
  PC_DIR=$R/d PC_SHARE=$S PC_ITEMS=$R/d/items.json PC_KEY=$KEY PC_SSH_PORT=$PORT \
    PC_STICK_HOSTKEY=$R/d/stick_host_key.pub PC_MIN_DISK_GB=100 PC_GAMES_GIB=${GAMES_GIB:-20} \
    PC_TIMER= PC_PHONE_PRELUDE=$R/phone-prelude PC_INSTALLED_ADDR=127.0.0.1 PC_BOOT_WAIT_S=${BOOT_WAIT:-900} \
    bash "$HERE/run.sh" 127.0.0.1
  ;;
check)
  echo "[127.0.0.1]:$PORT $(cut -d' ' -f1,2 "$R/d/pc_host_key.pub")" >"$R/kh.pc"
  sshvm "$R/kh.pc" 'set -x; cat /etc/hostname; uname -r; systemctl is-system-running; systemctl --failed --no-legend;
    id albus; findmnt -no SOURCE,TARGET,FSTYPE,OPTIONS / /home /games /boot;
    ls -la /games "/games/EA SPORTS FC 27" /home/albus /home/albus/Windows /home/albus/Windows/Documents/FanControl /home/albus/Windows/Videos/Captures;
    cat /home/albus/.bashrc /home/albus/.ssh/config; stat -c "%U %a %n" /home/albus/.ssh/config /games/*;
    getent shadow albus | cut -d: -f2 | cut -c1-3; cat /boot/limine.conf; efibootmgr; ip -br addr; systemctl is-active sshd NetworkManager'
  ;;
shot)
  printf 'screendump %s\n' "${2:-$R/screen.ppm}" | python3 -c '
import socket, sys
s = socket.socket(socket.AF_UNIX); s.connect(sys.argv[1]); s.recv(4096)
s.sendall(sys.stdin.read().encode()); import time; time.sleep(1); print(s.recv(4096).decode(errors="replace")[-200:])
' "$R/monitor.sock"
  ;;
*)
  sed -n 2,10p "$0"
  exit 1
  ;;
esac
