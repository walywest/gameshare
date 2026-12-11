#!/usr/bin/env bash
# Builds the signed APK and checks it: ./build.sh [gradle tasks...]
#   -> app/build/outputs/apk/release/app-release.apk
# The release key is made once in ~/.local/share/homelab-phone/ (never in the repo; back that folder up:
# an update signed with another key can't install over the app, and uninstalling erases what it stores).
set -euo pipefail
cd "$(dirname "$0")"
: "${ANDROID_HOME:=$HOME/android-sdk}"
export ANDROID_HOME
if [ -z "${JAVA_HOME:-}" ]; then
  jdk=$(nix build --no-link --print-out-paths nixpkgs#jdk21)
  JAVA_HOME=$jdk/lib/openjdk
  [ -d "$JAVA_HOME" ] || JAVA_HOME=$jdk
  export JAVA_HOME
fi
export PATH=$JAVA_HOME/bin:$PATH

KEYS=${HOMELAB_PHONE_KEYS:-$HOME/.local/share/homelab-phone/keystore.properties}
if [ ! -f "$KEYS" ]; then
  dir=$(dirname "$KEYS")
  mkdir -p "$dir" && chmod 700 "$dir"
  PW=$(head -c 24 /dev/urandom | base64 | tr -d '/+=')
  export PW
  "$JAVA_HOME/bin/keytool" -genkeypair -keystore "$dir/keystore.jks" -alias homelab-node -keyalg RSA -keysize 3072 \
    -validity 36500 -dname "CN=homelab node" -storepass:env PW -keypass:env PW >/dev/null
  (umask 077; printf 'storeFile=%s\nstorePassword=%s\nkeyAlias=homelab-node\nkeyPassword=%s\n' \
    "$dir/keystore.jks" "$PW" "$PW" > "$KEYS")
  unset PW
  chmod 600 "$dir/keystore.jks"
  echo "Made the release key in $dir (back it up)."
fi

./gradlew -q "${@:-testDebugUnitTest}" assembleRelease

apk=app/build/outputs/apk/release/app-release.apk
bt=$ANDROID_HOME/build-tools/$(ls "$ANDROID_HOME/build-tools" | sort -V | tail -1)
# Exactly these permissions: no storage, media or "all files" access, ever.
want="android.permission.FOREGROUND_SERVICE
android.permission.FOREGROUND_SERVICE_SPECIAL_USE
android.permission.INTERNET
android.permission.POST_NOTIFICATIONS
android.permission.RECEIVE_BOOT_COMPLETED
android.permission.REQUEST_INSTALL_PACKAGES
android.permission.UPDATE_PACKAGES_WITHOUT_USER_ACTION
android.permission.WAKE_LOCK"
got=$("$bt/aapt2" dump permissions "$apk" | grep -o "android\.permission\.[A-Z_]*\|[a-z][a-z.]*\.permission\.[A-Za-z_]*" | sort -u)
if [ "$got" != "$want" ]; then
  echo "The APK's permissions aren't the expected list:" >&2
  echo "$got" >&2
  exit 1
fi
"$bt/apksigner" verify "$apk"
echo "$apk: $(stat -c %s "$apk") bytes, sha256 $(sha256sum "$apk" | cut -d' ' -f1)"
