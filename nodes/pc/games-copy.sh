#!/usr/bin/env bash
# In WSL on the PC: copies game folders from C:\Games to the homelab, fast. Windows' own
# tar.exe reads them (~330 MB/s, where WSL's /mnt/c gives ~40), the stream is hashed here,
# packed with zstd on the homelab, then unpacked there and hashed again. Only a match
# counts as safe: the archive is renamed into place and added to the same manifest the
# archive agent keeps (<share>/.pc/games/manifest.json), which run.sh reads.
# Usage: games-copy.sh <folder name in C:\Games>...
set -euo pipefail
D=/home/dumbledoor/gameshare/games/.pc/games
TAR=/mnt/c/Windows/System32/tar.exe
T=$(mktemp -d /var/tmp/games-copy.XXXX)
log() { echo "$(date +%T) $*"; }

for g in "$@"; do
  case "$g" in
    "EA SPORTS FC 27") name=game-fc27 ;;
    "The Witcher 3 - Remastered") name=game-witcher3 ;;
    *) name=game-$(echo "$g" | tr 'A-Z ' 'a-z-' | tr -cd 'a-z0-9-') ;;
  esac
  read -r size files < <(python3 -c '
import os, sys
n = b = 0
for d, _, fs in os.walk(sys.argv[1]):
    for f in fs:
        n += 1
        b += os.lstat(os.path.join(d, f)).st_size
print(b, n)' "/mnt/c/Games/$g")
  # Room first: games pack to ~0.96 of their size; leave 3 GiB. Wait, never fail.
  need=$((size / 100 * 97 / 1048576 + 3072))
  while true; do
    free=$(ssh homelab "df -B1M --output=avail / | tail -1" | tr -d ' ')
    [ "$free" -ge "$need" ] && break
    log "$name: needs $need MiB free on the homelab, it has $free; checking again in 60 s"
    sleep 60
  done
  log "$name: sending $files files, $((size / 1024 / 1024 / 1024)) GiB"
  ssh homelab "mkdir -p $D && chmod 700 $D && rm -f $D/$name.tar.zst.part"
  (cd /mnt/c && "$TAR" -cf - -C 'C:\Games' "$g") |
    tee >(sha256sum | cut -c1-64 >"$T/$name.sha") >(wc -c >"$T/$name.bytes") |
    ssh homelab "zstd -T0 -3 -q -o $D/$name.tar.zst.part"
  sleep 1
  sha=$(cat "$T/$name.sha")
  sent=$(cat "$T/$name.bytes")
  log "$name: sent $((sent / 1024 / 1024)) MiB; checking it on the homelab"
  back=$(ssh homelab "zstd -dcq $D/$name.tar.zst.part | sha256sum | cut -c1-64")
  if [ "$back" != "$sha" ]; then
    log "$name: MISMATCH ($back vs $sha); not safe"
    exit 1
  fi
  packed=$(ssh homelab "mv -f $D/$name.tar.zst.part $D/$name.tar.zst && printf '%s  %s\n' $sha $name.tar > $D/$name.sha256 && stat -c %s $D/$name.tar.zst")
  ssh homelab "python3 - $D $name '$g' $size $files $sha $packed $sent" <<'PY'
import json, os, sys, time
d, name, folder, size, files, sha, packed, sent = sys.argv[1:]
p = os.path.join(d, "manifest.json")
m = json.load(open(p)) if os.path.exists(p) else {}
m.setdefault("items", {})[name] = {
    "name": name, "store": "homelab", "root": "/mnt/c/Games", "paths": [folder], "exclude": [],
    "size": int(size), "files": int(files), "fingerprint": "native-tar", "sha256": sha,
    "packed": int(packed), "sent": int(sent), "warnings": [], "at": time.time(),
    "file": name + ".tar.zst", "via": "tar.exe"}
m["updated"] = time.time()
tmp = p + ".tmp"
with open(tmp, "w") as f:
    json.dump(m, f, indent=1, sort_keys=True)
os.chmod(tmp, 0o600)
os.replace(tmp, p)
PY
  log "$name: safe on the homelab ($((packed / 1024 / 1024)) MiB packed)"
done
rm -rf "$T"
log "all games safe"
