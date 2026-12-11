#!/usr/bin/env bash
# Puts the release APK (from build.sh) on the homelab, where phones update themselves from:
#   <share>/Phone/homelab-node.apk   the APK (also the link for a first install)
#   <share>/Phone/homelab-node.json  {versionCode, versionName, sha256, size}: what the app checks every 5 min
# The APK goes in first and the JSON last, each with an atomic rename, so a phone never sees a JSON
# whose APK isn't there yet. Usage: ./publish.sh [ssh host, default homelab]
set -euo pipefail
cd "$(dirname "$0")"
host=${1:-homelab}
share=/home/dumbledoor/gameshare/games/Phone
apk=app/build/outputs/apk/release/app-release.apk
[ -f "$apk" ] || { echo "no $apk: run ./build.sh first" >&2; exit 1; }
: "${ANDROID_HOME:=$HOME/android-sdk}"
bt=$ANDROID_HOME/build-tools/$(ls "$ANDROID_HOME/build-tools" | sort -V | tail -1)
badge=$("$bt/aapt2" dump badging "$apk" | sed -n 1p)
code=$(sed -n "s/.*versionCode='\([0-9]*\)'.*/\1/p" <<<"$badge")
name=$(sed -n "s/.*versionName='\([^']*\)'.*/\1/p" <<<"$badge")
pkg=$(sed -n "s/.*package: name='\([^']*\)'.*/\1/p" <<<"$badge")
[ "$pkg" = lan.homelab.node ] && [ -n "$code" ] || { echo "unexpected APK: $badge" >&2; exit 1; }
sha=$(sha256sum "$apk" | cut -d' ' -f1)
size=$(stat -c %s "$apk")
json=$(printf '{"versionCode": %s, "versionName": "%s", "sha256": "%s", "size": %s}\n' "$code" "$name" "$sha" "$size")

scp -q "$apk" "$host:$share/.homelab-node.apk.new"
ssh "$host" "set -e; cd '$share'
  printf '%s' '$json' > .homelab-node.json.new
  chown dumbledoor:users .homelab-node.apk.new .homelab-node.json.new
  chmod 644 .homelab-node.apk.new .homelab-node.json.new
  [ \"\$(sha256sum .homelab-node.apk.new | cut -d' ' -f1)\" = '$sha' ]
  mv .homelab-node.apk.new homelab-node.apk
  mv .homelab-node.json.new homelab-node.json"
echo "published $name ($code), sha256 $sha"
