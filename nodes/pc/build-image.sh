#!/run/current-system/sw/bin/bash
# On the homelab, as root (a transient unit: systemd-run --unit=pc-image ... build-image.sh):
# builds the PC's CachyOS system image in a throwaway Arch container (image-inside.sh)
# from the CachyOS package cache, and puts it in <share>/.pc (a dot folder: never served):
#   system.tar.zst, system.tar.zst.sha256, packages.txt
# Log: /var/lib/homelab-pc/image.log. Scratch: /var/tmp/pc-image (the unpacked root is removed at the end).
set -euo pipefail
export PATH=/run/wrappers/bin:/run/current-system/sw/bin
SHARE=/home/dumbledoor/gameshare/games
D=/var/lib/homelab-pc
W=/var/tmp/pc-image
OUT=$SHARE/.pc
log() { echo "$(date '+%F %T') $*"; }

log "image build starts"
if findmnt -rn -o TARGET | grep -q "^$W"; then
  log "something is mounted under $W; not touching it"
  exit 1
fi
docker rm -f pc-image >/dev/null 2>&1 || true
rm -rf "$W/root" "$W/out"
mkdir -p "$W/out" "$OUT"
chmod 700 "$OUT"
cp "$D/image-inside.sh" "$W/inside.sh"
cp /var/tmp/pc-dl/packages.txt "$W/packages.txt"
cat "$D/pc_authorized_keys" >"$W/authorized_keys"

# pacman 7 skips a read-only cache and downloads everything again: give it a writable
# copy made of hard links (same disk, no extra space).
rm -rf "$W/cache"
cp -al "$SHARE/CachyOS/pkgs" "$W/cache"
docker pull -q archlinux:latest
docker run --rm --privileged --name pc-image \
  -v "$W/cache:/pkgs" -v /var/tmp/pc-dl/db/sync:/syncdb:ro \
  -v /var/tmp/pc-dl/pacman.conf:/dlconf:ro -v "$W:/w" \
  archlinux:latest bash /w/inside.sh

(cd "$W/out" && sha256sum system.tar.zst >system.tar.zst.sha256)
install -m 600 "$W/out/packages.txt" "$OUT/packages.txt"
mv "$W/out/system.tar.zst" "$OUT/system.tar.zst"
mv "$W/out/system.tar.zst.sha256" "$OUT/system.tar.zst.sha256"
chmod 600 "$OUT/system.tar.zst" "$OUT/system.tar.zst.sha256"
# The homelab's disk is tight: the unpacked root (~12 GB) is not kept; the archive is the image.
rm -rf "$W/root" "$W/cache"
log "image ready: $OUT/system.tar.zst ($(du -h "$OUT/system.tar.zst" | cut -f1)), $(cut -c1-16 "$OUT/system.tar.zst.sha256")…"
