# Homelab node (Android)

An app that lends an old phone's storage to the homelab: its own folders on the phone and on the SD card, served over WebDAV on the LAN.

## Install

1. Get the APK into the share as `Phone/homelab-node.apk`.
2. On the homelab page press **Phone app** and scan the QR code with the phone's camera, or open `192.168.1.11:8080/app` in the phone's browser. Install it, allowing "Install unknown apps" for the browser when asked. In the app, tap **Allow automatic updates** once.
3. Open **Homelab node** and press **Start**. It pairs on its first check-in; the phone then shows up on the page under Followers → Phones.
4. In App info → Battery, pick **Unrestricted**, or One UI may stop it.
5. Settings → Battery → More battery settings → turn on **Protect battery**. It stops charging at 85 %, which matters for a phone that stays plugged in.

## What it can see

- **Its own folders only:** `Android/data/lan.homelab.node/files` on internal storage and on the SD card.
- **On the homelab page:** Followers → Phones → **Files** browses what the phone lends and shares; files download to the computer you're on, folders as a .zip.
- **Folders you pick, read-only:** "Share a folder" opens Android's folder picker; the one folder you pick (and what's in it) is served under `shared/<name>/`. GET, HEAD and PROPFIND only: PUT, DELETE, MKCOL, MOVE and COPY into or out of it get 403. Android keeps the grant until "Stop sharing a folder". It refuses the top of the storage and `Download` itself; a folder inside them works.
- **No storage permission at all.** Android 11+ then keeps it out of the photos, downloads and other apps' files, and keeps other apps out of its folders.
- **The permission list** is exactly `INTERNET`, `WAKE_LOCK`, `FOREGROUND_SERVICE(_SPECIAL_USE)`, `RECEIVE_BOOT_COMPLETED`, `POST_NOTIFICATIONS`, and for updating itself `REQUEST_INSTALL_PACKAGES` and `UPDATE_PACKAGES_WITHOUT_USER_ACTION`. `build.sh` fails if the APK asks for anything else.
- **Updates itself:** every 5 minutes it reads `Phone/homelab-node.json` on the homelab. When a newer version is there, it downloads `Phone/homelab-node.apk`, checks its hash, and installs it without a tap (Android 12+: an app may update itself). Android 14 does that only once **Allow automatic updates** in the app is on (it opens "Install unknown apps" for this app); until then each update waits for a tap on its notification. Android accepts only an APK signed with the same key. To ship one: bump `versionCode`, then `./build.sh && ./publish.sh`.
- **Kept free:** it holds back "keep free" GB on the phone's storage (10 by default) and 1 GB on the SD card. Uploads past that get 507.
- **Uninstalling erases what it stores:** Android deletes an app's folders with it.

## Protocol

- **Check-in:** every 60 s, `POST http://<master>/svc/nodes/api/phone/hello` with `{id, model, android, app, ip, port, battery, charging, volumes:[{name, free, total, reserve}]}`.
  - The first reply carries `token`. The app keeps it in its private settings and never shows it.
  - Later hellos send `Authorization: Bearer <token>`.
  - **Re-pair** on the page lets the next hello get a new token.
- **WebDAV:** on `:8800`, top level `internal/` and `sd/`.
  - Methods: OPTIONS, PROPFIND (Depth 0/1, with quota), GET/HEAD with Range, PUT (Content-Length or chunked, written to `.partial/` then renamed), DELETE, MKCOL, MOVE, COPY.
  - Auth: `Authorization: Bearer <token>`, or Basic with the token as password.
  - Only peers in the private ranges, and only connections arriving over Wi-Fi or ethernet (never mobile data).

## Mounting it on the homelab (not wired up yet)

The token is in `<share>/.nodes/phones.json` (0600). Pass it through the environment, never on a command line:

```sh
export RCLONE_WEBDAV_BEARER_TOKEN=$(python3 -c 'import json,sys; print(next(p["token"] for p in json.load(open(sys.argv[1])).values() if p["name"]=="phone1"))' /path/to/share/.nodes/phones.json)
rclone mount :webdav: /mnt/phone1 --webdav-url http://<phone ip>:8800/ --webdav-vendor other --vfs-cache-mode writes
```

`rclone rcat :webdav:internal/x --webdav-url ...` streams with chunked PUT.

## Build

```sh
./build.sh          # tests, the signed release APK, the permission check, apksigner verify
```

- **Tools:** the Android SDK in `~/android-sdk` (`ANDROID_HOME`), and a JDK (`JAVA_HOME`, else `nix build nixpkgs#jdk21`). Gradle 9.4.1 via the wrapper, AGP 9.2.1 with its built-in Kotlin, no libraries.
- **The release key** is made on the first build in `~/.local/share/homelab-phone/` (keystore and passwords, 0600, never in git). **Back that folder up.** An update signed with another key won't install over the app, and uninstalling to get past that erases what the phone stores.
- **The output** is `app/build/outputs/apk/release/app-release.apk`.

## Limits

- **Speed:** Wi-Fi speed, and the phone's own flash.
- **Not tested on a real phone or an emulator yet.** The WebDAV part runs in JVM unit tests (`./gradlew testDebugUnitTest`).
- **Batteries:** Samsung can still kill background apps; Unrestricted battery and the ongoing notification are the defence.
