# Notes for agents working on MyHomeLab

Read this before changing anything. `README.md` is the user-facing manual; this file covers how the system works, the rules that keep the live server safe, and how to test.

## What this is

A home server on a Linux laptop, driven from a Windows/WSL machine on the same LAN. It started as **game-share**, a file mover with resumable transfers, and became a homelab that runs other services. Plain HTTP with no auth, **LAN only**, on purpose. Don't add internet exposure or Tailscale without the owner asking.

```
server/            Go server (port 8080): file API, CD updates, service supervisor, homelab page
  main.go          file API (list/tree/upload/delete/dl/speed), startup, signals. /api/tree takes
                   skip=archives and busy=refuse (409 while a service writes there) for the page; gs sends neither
  update.go        CD: POST /api/update -> git pull, then rebuild+exit 75 or reconcile services
  services.go      the reconciler: homelab.json -> running processes, /svc/<name>/ proxy
  storage.go       GET /api/storage (disk, folder sizes, .rar folders) and /api/transfers (live, read from file offsets)
  disk.go          GET /api/disk: the whole disk the share is on, scanned in the background (labels, categories,
                   biggest list, a browsable tree); POST /api/disk/delete with its safety checks (see "Storage")
  folders.go       GET /zip (folder as a stored zip, streamed; skip=archives for extracted files only),
                   POST /api/archives/delete (RAR volumes only), POST /api/extracted/delete (all but the download)
  web.go, web/     the homelab page (single embedded index.html, vanilla JS, no CDN). One page per area
                   (sidebar, #/<page>, Files keeps #/files/<folder>; PAGES and showPage() in index.html);
                   renderOverview() draws the Overview cards and sidebar counts. Folder downloads
                   ("folder downloads" in index.html) write into a picked folder with the File System Access API
  preflight.go     disk/NIC checks printed at startup
client/            gs: Bubble Tea TUI for transfers (runs in WSL). Its only homelab link is `U` (update)
modules/fitfast/   FitFast downloader (Python), imported with git subtree (history kept)
  app/manager.py   headless server-side download engine (queue, aria2, retries, extract)
  app/hosts.py     one plugin per file host (FuckingFast, BuzzHeavier, DataNodes, Pixeldrain): fast resolve, browser steps
  app/scraper.py   FitGirl pages: FuckingFast and DataNodes links, paired by file name (pair_mirrors); game updates (parse_updates)
  app/schedule.py  when a download may run: half-hour slots in Casablanca time, a start time
  app/pages.py     link grabber for any web page: plain fetch, public addresses only, no site-specific code
  app/resolver.py  shared: errors, curl_cffi session, filename helpers, the Camoufox driver
  app/web.py       HTTP API: /api/status, /api/downloads*, /api/jobs* (link grabber / check)
  app/tui.py       LEGACY Textual UI. Kept for reference; nothing runs it. Don't extend it
  tests/           unittest: manager (fake aria2 + resolver), hosts and link grabber, game updates (canned pages)
modules/nixos/     NixOS admin unit (Python, stdlib only): the box's OS, gated by the root password
  admin/root.py    run a command as root: su (root's password) or sudo, typed into a pty
  admin/system.py  facts, /etc/nixos files (+ backups), generations, root jobs as systemd units, auto-rollback,
                   usb_write (the follower stick: a whole USB disk, an .iso from /nix/store)
  admin/server.py  HTTP API on 127.0.0.1:8790 (/svc/nixos/), sessions, lockout, audit log
  nixosctl.py      CLI client for the API: how an agent drives the box (see "NixOS unit" below)
  tests/           unittest with fake su/sudo/systemd-run/profiles; nothing touches the real system
nodes/             flake for followers (see "Followers" below): the USB stick and the follower system
  installer.nix    the stick: NixOS's minimal ISO + homelab-install on tty1
  install.sh       homelab-install: hello -> plan -> countdown -> disko -> nix copy -> nixos-install
  follower.nix     a follower: NFS export of /srv/share, hello timer, never sleeps, weekly nix.gc
  wifi-stick.nix, wifi-follower.nix  Wi-Fi without a cable (see "Followers": Wi-Fi)
  tests/wifi.nix   NixOS VM tests of both, with simulated radios
  desktop.nix      the master's desktop on a follower (HOMELAB_DESKTOP=<master's nix-config>): its Hyprland files and packages
  mission.nix      mission mode (HOMELAB_MISSION=1): the follower runs the homelab (page + FitFast) while the master is out of sight
  mission/pack.sh  on the master: packs the deployed server, FitFast, its venv and browser into a bundle the cache serves
  mission/watch.sh on the follower, every 30 s: undock/dock, and the downloads the page sends it (tests/test_mission_watch.py)
  tools/rarview.py  a stored RAR4 set's files as read-only files (FUSE on /dev/fuse, stdlib): no extracting (tests/)
  tools/serve-installer.sh  a temporary read-only SMB share of such a view, to one machine only
  tools/install-helper.ps1  on the owner's PC, elevated: runs the installer from the share, at the priority in control.txt
  tools/copy-agent.py  rsync onto a follower that the page follows and steers (Transfers: pause, resume, speed)
  power.nix, power/powerd.py  energy saving that keeps a machine reachable: screen off, power-saver when idle
  disk.nix         disko: BIOS boot, ESP, 20G root, the rest as the data disk
  common.nix, keys.nix  both: key-only SSH (Claude's and the owner's keys), the master's cache
modules/nodes/     the nodes service (Python, stdlib only) on 127.0.0.1:8791 (/svc/nodes/)
  nodesvc/service.py  image build, the machines' registry and states (hello, progress, cancel, retry, forget)
  nodesvc/builds.py   one nix build at a time; GC roots under <share>/.nodes/roots
  nodesvc/cache.py    harmonia on a private unix socket; /cache/ lets through only the roots' closures
  nodesvc/phonefs.py  a phone's files for the page, read-only (list, one file, a folder as a zip)
  tests/           unittest with a fake nix, nix-store and lsblk
phone/             Homelab node, an Android app (Kotlin, no libraries): a phone lends its app's own folders over WebDAV
  app/src/main/java/lan/homelab/node/Dav.kt  the WebDAV subset rclone uses (plain JVM; DavTest runs it)
  build.sh         tests, signed release APK, the exact-permissions check (key in ~/.local/share/homelab-phone)
  publish.sh       puts the APK and its version file on the homelab; phones update themselves from it
homelab.json       desired state: which services run and how
devenv.nix         ONE devenv for everything (Go server package, python venv, aria2, unar)
```

## How the live server runs

On the box, the homelab is the systemd service **`homelab.service`**, defined in the owner's NixOS config (`~/Desktop/nix-config/modules/homelab.nix`). It runs, as dumbledoor, `devenv shell --no-tui --no-reload -- serve --cd /home/dumbledoor/gameshare/games` from the repo at `/home/dumbledoor/gameshare`.
- It starts at boot and restarts on failure (`Restart=always`).
- It skips, rather than fights, while something else holds port 8080 (an `ExecCondition`): someone can still run `serve` by hand after `systemctl stop homelab`.
- A NixOS switch never restarts it (`restartIfChanged = false`), because switches can be run from inside it.
- `--no-reload` matters: an interactive `devenv shell` keeps a Nix daemon connection that blocks Nix upgrades (see Status).

The `serve` script (in `devenv.nix`) is a bash loop:

1. `go build` `server/` to `$DEVENV_STATE/game-share-cd` with the **pinned** Go (`${pkgs.go}`, Go 1.26 from `devenv.lock`) and `CGO_ENABLED=0 GOTOOLCHAIN=local`.
2. Run it with `GAMESHARE_CD=<repo>` and `GAMESHARE_GO=<go>`.
3. If it exits **75**, loop and rebuild. Any other exit ends serve.

`POST /api/update` (gs `U`, or the page's button) runs `git pull --ff-only`. Then:

- **`server/` changed:** test-build it. If the build works, stop all services and exit 75. If it fails, keep running and report `buildErr`.
- **Otherwise:** reload `homelab.json` and reconcile right away. The response lists `services` changes and `manifestErr`.
- **`scripts.serve` text in `devenv.nix` changed:** set `shellChanged`. The running bash loop never re-reads itself, so this is the one change that needs a restart: `ssh homelab systemctl restart homelab`.

Git auth comes from `GIT_PASS` in `.env` (repo root or `server/`), fed through a self-askpass. git is never allowed to prompt. See `update.go`.

## Services (`server/services.go`)

- The manifest is decoded with `DisallowUnknownFields`, and names must match `[a-z0-9_-]`. Fields are documented in README "Declaring services".
- **Spec hash:** a hash of the JSON entry plus `git ls-tree HEAD -- <watch paths>`. A different hash means a restart. Only **committed** files count, so uncommitted local edits don't restart anything.
- **`devenv: true`** runs `devenv shell <flags> -- bash -c 'cd "$0" && exec "$@"' <dir> <run...>` from the repo root.
  - The flags (`--no-tui --no-reload --refresh-eval-cache`) are probed from `devenv shell --help`, because an unknown flag would break every start on an older devenv.
  - Inherited `DEVENV_*`, `DIRENV_*`, `GAMESHARE_*`, `VIRTUAL_ENV`, `IN_NIX_SHELL` and `PYTHON*` vars are stripped, so the nested shell is clean.
  - `devenv` is looked up on PATH, then in the usual Nix profile paths.
- **Process group:** `Setpgid` + `Pdeathsig`. A stop sends SIGTERM to the group, waits 15s, then SIGKILL. The PGID is written to `<root>/.homelab/<name>.pgid`, so leftovers from a `kill -9`'d server get cleaned up before the next start.
- **States:** `starting`, `running`, `unhealthy`, `exited`, `crashloop`, `failed`, `stopping`, `stopped` and `disabled`.
  - Crash backoff runs from 2s up to 5min. A run over 1min resets it.
  - Health has to pass within `startupSeconds` (20 min default for devenv services, because the first start builds the venv), and later failures for 30s cause a restart.
- **Proxy:** `/svc/<name>/*` goes to `127.0.0.1:<port>/*`. When the service is down it answers 503 JSON.
- **Busy paths:** `busy` endpoints return `{"paths": [...]}` relative to the share. `handleDelete` refuses those paths, their parents and their children. A service that doesn't answer within 1s is skipped.
- **API:** `GET /api/services`, `GET /api/services/{name}/logs?n=`, `POST /api/services/{name}/restart`, `POST /api/reconcile`. `/api/version` also includes `services`.

## FitFast service

- It runs bound to `127.0.0.1:8787`. Loopback means **open access** (no PASS): the Go server is the gate. Bound anywhere else, it still requires `PASS` from `.env`, as before.
- `FITFAST_ROOT` is the shared folder:
  - games download to `<root>/FitFast/<Game>/`;
  - the queue is in `<root>/.fitfast/queue.json`, written atomically;
  - per-folder `.fitfast.json` manifests (from `app/state.py`) are what make resume correct. Read the long docstring in `state.py` before touching completeness logic.
- **Engine:** one aria2 daemon, one resolver thread, games one at a time, and parts in parallel.
  - **Resolving:** links go through `SubprocessResolver`, which tries curl_cffi first and falls back to Camoufox in a killable subprocess. What each host needs is a plugin in `hosts.py` (`fast_resolve`, `browser` steps, `filename`). A new host: subclass `Host`, add it to `HOSTS`, and test its parsing with canned pages in `tests/test_hosts.py`. Probe it live first, read-only (page, download button, a 1-byte Range request), never with a real download.
  - **Retries:** the TUI's rules apply (`MAX_FAILS_WITHOUT_PROGRESS = 8`, exponential backoff).
  - **Connections:** per host (`Host.connections`). FuckingFast: **one per file**, because its CDN breaks bounded Range requests (see the `downloader.py` docstring); the daemon's global `--split=1` stays for it. BuzzHeavier: 8, since it caps each connection at ~350 KB/s and answers bounded ranges correctly. A split download's partial has holes and reaches full length early, so `state.py` takes `split=True` for those: no healing, and a file with holes never counts as finished (read its "Split downloads" docstring).
  - **From the last file** (`reverse` on `POST /api/downloads`, the page's checkbox; 2026-12-04): parts go to the resolver, and so to aria2, from the last one back. It's for splitting a package with a follower on a mission: it starts from the first part away from home, the master from the last, and the halves meet. Saved in the queue and carried to a follower's inbox.
  - **Schedules** (2026-12-25, owner's ask): `Game.schedule` is `{slots, tz, after}` (`schedule.py`). `_apply_schedules` runs each tick and sets `Game.held`: `schedule` (outside its hours) or `turn` (another, scheduled game has its hours, so it goes first).
    - A hold pauses the game's aria2 downloads but leaves `state` alone, so it never mixes with a pause by hand. Setting a schedule ends such a pause (`set_schedule`). Links that expired meanwhile fail once and are resolved again.
    - Hours are Casablanca time (`FITFAST_TZ` in `homelab.json`), whatever the browser is set to: the owner's PC runs on Europe/Paris and they don't want that. The server sends the clock and the labels, since browsers can have older time zone data.
    - `POST /api/downloads` takes `schedule: {slots, delay_minutes}`; `POST /api/downloads/<id>/schedule {schedule}` changes it (null: any time). Followers don't get schedules: their inbox and `watch.sh` don't carry them.
    - Tests: `tests/test_schedule.py`, with a clock the test moves.
  - **Link grabber:** a job (`/api/jobs`) resolves each link and, for hosts with `probe`, asks for one byte to learn the exact size. `POST /api/downloads` with `job`, `sources` and `title` queues the picked links as a package; with `text` of links that carry no filenames, it runs a job with `autostart` and queues once checked.
  - **Game updates** (2026-12-12): `scraper.parse_updates` reads each `<h3>Game Updates…` box (the div after it; the "Discussion" link below isn't an update) into entries `{key, name, source, join, direct, links, set}`. Their links never become repack parts, nor do those of boxes inside an `su-spoiler` (an older build), which aren't kept. `direct` entries (a host with a plugin) are one archive set each; the rest are one protector link each plus their "| FC Mirror" copies.
    - On the game (`Game.updates`, `with_updates`, `release`, `newer`, `extracted`): a direct update gets parts with `sub = Updates/<folder>`, its own `.fitfast.json` (`_state(g, sub)`), resolved after the repack's parts and extracted once per folder (`_to_extract`). Games saved as done before this load with `extracted=[""]`, so they're never re-extracted.
    - Parts are added only when the game is done/failed or hasn't started (`_open_for_parts`); mid-turn, updates are only recorded. `POST /api/downloads/<id>/update {key}` or `{key, text}` (pasted links, which a one-line `prompt()` can run together) and `/check` (202).
    - `_maybe_check` re-reads one finished game's page per `CHECK_GAP_S` once `UPDATE_CHECK_S` (12 h) has passed, browserless only. New direct updates requeue the game at the end; `newer` is set when none of its files are on the page any more. `_choose_folder` avoids a `FitFast/<title>` holding another repack's files of the same names.
    - **Link protectors are the owner's job.** filecrypt.cc and keeplinks sit behind Cloudflare and captchas, and getting past them automatically (TLS impersonation, Camoufox, captcha solving) was refused as unauthorized access. Don't build it: the card links the container and takes pasted links.
    - Tests: `tests/test_updates.py` (canned pages, the manager with the fakes, the web API).
  - **SIGTERM:** stops aria2 cleanly, which keeps its control files, then saves the queue.
- If the Camoufox browser is missing, it installs in the background on start (`BROWSER` status in `/api/status`). Fast resolving works without it.
- `PYTHONUNBUFFERED=1` is set in `homelab.json`, so its logs reach the page live.

## Controlling the box: SSH

The owner wants agents to have full control of the server **over SSH**. They don't want to walk to the box, so do the work yourself rather than handing them steps to run there.

- `ssh homelab` is root@192.168.1.11 with the dedicated key `~/.ssh/myhomelab_claude` on the WSL machine (entries in `~/.ssh/config`; `homelab-me` is the owner's login as dumbledoor).
- SSH is key-only (`modules/ssh.nix` in the NixOS config): no password works over SSH, for anyone.
- **The NixOS config is `/home/dumbledoor/Desktop/nix-config`**, a flake in the owner's git repo, usually with uncommitted work of theirs. Never build `/etc/nixos` (a stale copy).
  - Edit files as dumbledoor (`runuser -u dumbledoor -- ...`), so ownership stays theirs.
  - `git add -N` new files, because a flake only sees tracked files.
  - Rebuild as root with `nixos-rebuild <action> --flake /home/dumbledoor/Desktop/nix-config#dumbledoor`. The repo is a git `safe.directory` in `/etc/gitconfig`, so root may read it.
  - Commit only your own files (`git commit --only -- <paths>`, as dumbledoor). Leave the owner's work alone, and don't push their repo unless asked.
- **A plain SSH switch has no auto-rollback.** Use `nixos-rebuild test` first (a reboot undoes it), or switch through the NixOS unit (below), which arms one. Verify (homelab answers, `systemctl --failed` is empty, the change works) before making it permanent. If something's wrong: `nixos-rebuild switch --rollback`.
- **Ask first** before deleting generations, `nix-collect-garbage -d`, or anything that touches networking, users, SSH, the bootloader or disks: a mistake there can cut off the box itself.

## NixOS unit (`modules/nixos/`)

The owner's page for the box's NixOS: reading the config, and quick buttons (rebuild, generations, garbage collection, a root console). Agents use SSH instead; this unit is for the owner. Its API and `nixosctl` still work, and switching through them gives the auto-rollback described below.

- **Access:** the page, or `nixosctl ...` in the devenv shell. The root password is **not stored anywhere**: `nixosctl unlock` (or the page) asks for it and keeps only a session token (30 min idle, 12 h at most). Never ask for the password in chat, and never create or read a password file.
- Pushing changes under `modules/nixos/` restarts the unit, which ends every session.
- **Which config:** the folder in `NIXOS_ADMIN_CONFIG` (`homelab.json`), the box's live flake, not `/etc/nixos` (see Status).
- **Workflow for a config change:**
  1. `cat <file>` it to a local scratch copy, edit that, then `diff <file> <copy>` to check the change.
  2. `put <file> <copy>`: the unit checks it parses and keeps the previous version (`backups`, `restore`).
  3. `rebuild dry-build --follow` to evaluate it, then `rebuild test --follow` or `rebuild switch --follow`.
  4. Verify before confirming: the homelab answers (`/api/version`), the services are `running`, and whatever the change was for works (use `run` for `systemctl status`, `journalctl -u ... -n 50 --no-pager`). Only then `confirm`. If anything's off, don't confirm: it rolls back by itself after 180 s, or `rollback` at once.
- **Ask first** before deleting generations, `gc --all`, booting into a different generation, or anything that touches networking, users, SSH, the bootloader or disks. A wrong change there can lock the owner out of a box nobody is sitting at.
- **How it works:**
  - The unit runs as the homelab user. Root commands go through `su -l root -c` (root's password), or `sudo -S` when root has no password, typed into a pty (`root.py`). Echo is turned off and the password is masked out of any output.
  - Jobs are transient root systemd units (`homelab-nixos-<id>`). Their scripts and logs live in `/var/lib/homelab-nixos/jobs`, which only root writes to: root copies each script in, so nothing root runs can be changed by the homelab user. Job metadata, `confirm/<id>`, backups and `audit.log` are in `<share>/.nixos-admin`.
  - Auto-rollback: a successful activation arms `homelab-nixos-rollback-<id>`, a root timer that runs `<id>.undo.sh` after `CONFIRM_S` (180 s) unless `confirm/<id>` exists. Confirming needs no root: it only creates that file.
  - Not NixOS (no `/etc/NIXOS`, no `/run/current-system/nixos-version`): the unit says so in its status and refuses actions, without failing.
- Test it with `cd modules/nixos && python -m unittest discover tests`. To try the page against a fake NixOS, point the `NIXOS_ADMIN_*` variables (see `system.py`) at a temp config, profiles and fake `su`/`systemd-run`, as the tests do.

## Followers (`nodes/`, `modules/nodes/`)

The box's one disk filled up, so other machines on the LAN become **followers**: they lend their disk, they don't replicate anything. Phase 1 (done): a stick that installs a follower by itself, and each follower exporting its data disk over NFS. Phase 2 (not started): the master mounts them (NFS, soft, automount) and pools them into the share with mergerfs.

- **Builds.** The service runs `nix build --impure path:<repo>/nodes#<attr>`. Per-build values come from `HOMELAB_*` variables (`flake.nix`), so they stay out of git:
  - `HOMELAB_MASTER`: host:port of the page as followers reach it (the default route's source address, `:8080`).
  - `HOMELAB_CACHE_KEY`: the cache's public key.
  - `HOMELAB_NODE`, `HOMELAB_DISK`: the follower's name and target disk.
  - `HOMELAB_WIFI_SSID` (every build) and `HOMELAB_WIFI_PSK` (the stick's build only): the Wi-Fi, from `<share>/.nodes/wifi.json`.

  On the box, `NODES_NIXPKGS=flake:nixpkgs` (in `homelab.json`) overrides the input with the system's own nixpkgs, so a follower is made of what the master already has. Without it, builds use `nodes/flake.lock`.
- **Build image:** the ISO, plus a template follower whose closure brings in the shared packages. A machine's own build then takes seconds. It refuses with less than 8 GB free (`NODES_MIN_FREE`).
- **The stick protocol** (`install.sh`):
  1. `POST /api/hello` with stage `stick`, the MAC, IP and the disk it picked (the largest non-USB disk of 32 GB or more, by its `/dev/disk/by-id` name).
  2. The first hello registers the machine and queues its build (`follower` + `follower-disko` for that disk). The reply is `wait`, `install` (with a plan: name, system, disko script, cache URL, countdown) or `hold`.
  3. During the countdown and the install, `POST /api/progress` carries each step. The reply to a countdown report carries `cancel`.
  4. Once installed, the follower's timer sends a hello with stage `follower` every minute.
- **Never erase twice unasked:** a stick that boots on an installed follower, or mid-install, gets `hold` until Retry on the page. Install failures report the step and leave the stick up with SSH open.
- **State** lives in `<share>/.nodes`. The file API never serves dot-folders.
  - `nodes.json` and `image.json`;
  - `roots/`: GC roots of every build;
  - `cache-key.sec` (0600) and `cache-key.pub`;
  - `run/`, 0700: harmonia's socket and config;
  - `tools/harmonia`.
- **Cache:** harmonia (from the same flake) listens on a unix socket that only the service reaches. `/svc/nodes/cache/` forwards narinfo and NAR requests only for paths in the closures of `roots/` (`cache.py`).
  - A plain `/svc/cache` would have served any store path to the whole LAN, `/etc` files included.
  - Forget drops a machine's roots, and with them its paths from the cache.
- **Writing the stick** goes through the NixOS unit (`POST /svc/nixos/api/usb/write`, root session).
  - **Device:** `/dev/sdX` only, and `lsblk` must say a whole disk with `TRAN=usb` holding plain partitions (no crypt, LVM or RAID).
  - **Mounts:** the box's desktop (udisks) automounts every stick under `/run/media/<user>/`, so those are allowed: the root job runs `umount -A` on them. A mount anywhere else, or swap, is refused. Until 2026-12-03 any mount refused the write, which with the automount meant no stick could ever be written from the page.
  - **Image:** an `.iso` inside `/nix/store`.
  - **Checked twice:** the root job checks all of it again before `dd`, since device names change when sticks come and go.
  - **Read back:** after `dd` it flushes the device's buffers and `cmp`s the stick against the image.
  - **Or elsewhere:** `GET /svc/nodes/api/image/iso` downloads the image (only the `.iso` under the `roots/image` GC root) for balenaEtcher or Rufus in DD mode.
  - **Booting it:** UEFI only is fine. Secure Boot must be off (nothing is signed); a firmware that refuses the loader often just returns to its boot menu.
- **Changing the stick or the master** (`installer.nix`, `install.sh`, `common.nix`, the box's address, the cache key) needs **Rebuild** on the page. The image card says when it's out of date. Followers already installed keep their system; they don't update from the master yet.
- **Wi-Fi** (`POST /svc/nodes/api/wifi {ssid, psk}`; the API only ever returns the name):
  - **The stick** (`wifi-stick.nix`) gets a NetworkManager profile (the installer profile runs NetworkManager), so a cable works as before. The password is in its store, and so in the master's store and the downloadable `.iso`: the owner accepted that ("not that much of a secret", 2026-12-03).
  - **The follower** (`wifi-follower.nix`) gets wpa_supplicant with `secretsFile = /etc/homelab-wifi.secrets` and `pskRaw = "ext:psk_homelab"`. `install.sh` copies that file from the stick onto the disk, and a tmpfiles `z` rule hands it to the `wpa_supplicant` user at boot. So the follower's system, and the cache serving it, never hold the password. Without a Wi-Fi card, wpa_supplicant just waits.
  - **Tested** with `mac80211_hwsim` in NixOS test VMs (`nodes/tests/wifi.nix`, see Testing; an AP in its own netns with hostapd and dnsmasq): the follower and the stick each associate, get a lease and ping, with a password holding `$ @ ! \`. Not yet on real hardware.
- **Mission mode** (`mission.nix`, node1 since 2026-12-03; the owner chose FitFast and the page only, an automatic start, and downloads that stay on the follower):
  - `homelab-mission-watch.timer` runs `nodes/mission/watch.sh` every 30 s; it checks `http://<master>/api/version`. Out of sight for 2 checks on another network, or 20 (10 min, longer than the master's 05:00 reboot) on the home SSID: it starts `homelab-mission.service`, the bundle's Go server on :8080 with FitFast, sharing `/srv/share`. At once if its FitFast has unfinished downloads (queued, scraping, downloading, extracting, paused).
  - **Downloads from the page** (owner's ask, 2026-12-03): "Download on" in Downloads sends links to a follower instead. The master never connects to a follower (no port is open on one, which matters on public Wi-Fi):
    - The page puts downloads and actions (pause, resume, retry, remove) in the follower's `inbox` at the nodes service (`nodes.json`).
    - In sight, the watcher checks in with `POST /svc/nodes/api/nodes/<name>/mission`. It sends its FitFast queue and the ids it handed over (`taken`) or that FitFast refused (`failed`), and gets back what's left.
    - It starts its homelab for the work and posts each item to its own FitFast (`text`, so the follower checks the links itself). An item is "taken" only once FitFast answered; one that couldn't be delivered is tried again next time.
    - The page shows the follower's queue as it last reported it ("On node1"), and as away after 2 min without a check-in.
    - At home its homelab stops once nothing is unfinished, the inbox is empty and nothing was taken in the last 5 min (a link check needs time to queue), unless started by hand. A download that's running when it leaves just carries on.
  - `mission status|start|stop|install <bundle>` (root). `start` holds it up until `stop`. `stop` pauses the automatic start until new work comes from the page, `mission start`, or a move between home and away (counted only past the thresholds above, so a master restart isn't one).
  - The bundle: `nodes/mission/pack.sh` on the master (as root) packs the running `game-share-cd`, `modules/fitfast` at HEAD with a FitFast-only `homelab.json` (no devenv), the venv, the active Camoufox build (with its `.0.5_FLAG`, or camoufox tries to wipe the folder), and devenv's environment trimmed to what FitFast runs. It roots the bundle and its store paths as `roots/mission*`, so the cache serves them. `mission install` copies them from the cache only and unpacks onto the data disk (`/srv/share/.mission`); `~/.cache/camoufox` links there. The venv's wheels run through nix-ld.
  - Packs only what's deployed: after a FitFast change, pack again and `mission install` on the follower.
- **Desktop and mission builds are by hand for now.** The nodes service doesn't pass `HOMELAB_DESKTOP` or `HOMELAB_MISSION`, so Rebuild or Retry for node1 on the page would build it without them. node1's own builds ran on the master with `--option substituters ""` (nothing from the internet), then a switch job on node1 that copies from the cache only and rolls back if the network is gone afterwards.
- **Never boot a real machine off the stick as a test,** and never write a real stick, unless the owner is there for it. Rehearse in QEMU (Testing).
- **Since 2026-12-04, node1 is built with the master allowed to substitute.** The master's 05:00 upgrade plus its GC can remove the build toolchain of the nixpkgs node1 is pinned to, and an offline build then wants to bootstrap stdenv from source. Dry-run first: it should be a few MiB of fetches on the master. node1 itself still copies only from the master's cache.

## Phones as storage (`phone/`, 2026-12-08)
The owner asked for an APK so their old Galaxy A72 lends storage to the homelab, isolated from their personal data.
- **Isolation is the design:** no storage permission at all, so the app sees only `getExternalFilesDirs` (its own folder on the phone and on the SD card), and so does the homelab through it. `build.sh` fails unless the APK's permissions are exactly INTERNET, WAKE_LOCK, FOREGROUND_SERVICE(+_SPECIAL_USE), RECEIVE_BOOT_COMPLETED, POST_NOTIFICATIONS, plus REQUEST_INSTALL_PACKAGES and UPDATE_PACKAGES_WITHOUT_USER_ACTION for its self-update (they reach no data). Don't add a library that brings more.
- **Shared folders** (2026-12-11, owner's ask): "Share a folder" grants one folder through the system folder picker (SAF, `ACTION_OPEN_DOCUMENT_TREE`, a persisted read grant), which needs no permission. `Shares.kt` serves each as `shared/<name>/`, **read-only** (`Dav.kt` refuses every write there with 403; `DavTest.sharedFolders`).
- **Self-update** (2026-12-11, owner's ask): `phone/publish.sh` puts the release APK and `homelab-node.json` (versionCode, sha256, size) in `<share>/Phone/`. Every 5 min the app (`Update.kt`) checks the JSON, downloads a newer APK, checks hash, package and version, and installs it with PackageInstaller and `USER_ACTION_NOT_REQUIRED` (an app updating itself, Android 12+): no tap. Android takes only an APK signed with the release key. If Android still wants a tap, a notification asks. `MY_PACKAGE_REPLACED` starts the service again. **Android 14 installs it silently only once "Install unknown apps" is allowed for the app** (otherwise `isInstallDisabledForPackage` makes it ask); the app's "Allow automatic updates" button opens that setting. So: `phone/build.sh && phone/publish.sh` ships an update; bump `versionCode` first.
- **The app:** a `specialUse` foreground service (no time limit, unlike `dataSync`) with a partial wake lock and a Wi-Fi lock. It serves WebDAV on :8800 and checks in every 60 s.
  - **Auth:** Bearer token, or Basic with it as password.
  - **Network:** private peers only, over wlan/eth, never mobile data.
  - **Space:** a "keep free" reserve, 507 past it.
- **Pairing** (`modules/nodes`, `phones.json` 0600):
  - The first hello gets the token, once.
  - Later hellos must carry it (409 otherwise).
  - Re-pair on the page lets the next hello get a new one.
  - Forget drops the record and token, nothing on the phone.
  - Offline after 180 s.
  - Tokens are kept for mounting later (`rclone mount` with `RCLONE_WEBDAV_BEARER_TOKEN`); the API never returns them.
- **The release key** is outside the repo, in `~/.local/share/homelab-phone/` on the WSL machine. Losing it means an update can't install over the app, and uninstalling erases the phone's stored data.
- **The APK on the box:** `<share>/Phone/homelab-node.apk`. Its short link is **`/app`** (`web.go`: a redirect to `/dl`, which serves `.apk` as `application/vnd.android.package-archive` so Android offers to install it). The page's **Phone app** (sidebar, and Followers → Phones) opens a dialog with that link as a QR code to scan with the phone's camera, or one big Install button when opened on Android. The QR encoder is vanilla JS in `index.html` (no library); `server/web/qr-check.sh` decodes its output with zbarimg for versions 1–10.
- **Tested on an Android 14 emulator** (2026-12-11, API 34 `default` image, KVM; a fake homelab answering hello and `/dl`): the folder picker grant and `shared/` over WebDAV (listing, full and ranged reads match, every write 403), and self-update 1.2 → test build → 1.3 with no tap in ~4 s, the service back after it and the share kept.
- **Browsing a phone from the page** (2026-12-11, owner's ask): **Files** on a phone's card (Followers → Phones) lists its top level (`internal/`, `shared/`) and opens folders; files download as they are, folders as a stored zip. The nodes service does it (`nodesvc/phonefs.py`: `GET /api/phones/<name>/ls|file|zip/<path>`), with the token it holds: the page never sees it. Read-only, Range passes through, 409 while the phone is offline. Tested with a fake phone answering like `Dav.kt` (`TestPhoneFiles`) and through the Go proxy in headless Chrome.
- **Not yet:** mounting phones on the master (phase 2, with the followers). rclone interop is untested.

## Storage: the whole disk (`server/disk.go`, 2026-12-15)
The owner couldn't see what filled the box: the old view counted only the share's visible files (7.7 GB of 170 GB used) and called the rest "everything else". They asked for that visibility and an easy way to delete what they don't need.
- **The scan** walks the filesystem the share is on (from its mount top, one device), on a locked thread at nice 19 and idle I/O class. It counts allocated blocks (like du) and each hard link once, keeps the 40 largest entries ≥ 1 MiB per folder, and flags folders it can't read, git repositories and GTA VI up the tree. The box: 815k files in ~80 s, 220 MB peak RSS, handed back after (`debug.FreeOSMemory`).
  - **When:** the first `GET /api/disk`, then when it's older than 15 min or after a delete (other deletes call `diskChanged`). Nothing scans at startup or from the Overview.
- **Places** (`diskPlaces`): patterns over `~` (the server user's home), `@` (the share) and `%repo`, first match wins. A place gives a label and note, a category, `Unit` (one item in the biggest list), `Open` (look inside), `Opaque` (keep nothing inside: the Nix store) and `Keep`, the reason it stays (`Deep`: for everything under it too). Steam games are found by `steamapps/common/<dir>` and named from `appmanifest_*.acf`. The active Camoufox is read from camoufox's `config.json`.
- **Deleting** (`POST /api/disk/delete?path=<absolute>`) refuses:
  - anything outside the home or the share, and any `Keep` place or what's under a `Deep` one;
  - a path holding a literal kept place;
  - anything not owned by the homelab's user;
  - a busy service path or an upload in progress;
  - anything that, walked again just before deleting, holds a `.git`, a GTA VI name or another user's folder.

  Read-only folders (Go's module cache) are made writable first. A Steam game also loses its manifest and `shadercache/<appid>`.
- **Root-owned folders show as "Not readable here"**: used minus measured, named by `deniedView` (the owner's own first). On the box that was the PC migration copy `.pc` (66 GB) and `.migration*`, made by root during the migration; the homelab can measure and delete them only once they belong to the homelab's user.
- **Tests:** `server/disk_test.go` builds a fake home (Steam, Flatpak data, code, GTA VI, Camoufox, hard links, sparse and unreadable files). The page was driven in headless Chrome over CDP: against the box's real disk (read-only, a second server on :18080 behind an SSH tunnel) and against a fake tree on tmpfs (Uninstall, refusals).

## Copies onto a follower from the page (`nodes/tools/copy-agent.py`, 2026-12-05)
The owner asked to follow, pause and throttle a big copy (GTA VI's installed folder, 224 GB, from the PC onto node1) from the page.
- **The agent** runs where the files are (WSL, as a `systemd-run --user` unit so it outlives a session): rsync over ssh at `nice 19`/`ionice -c3`, `--partial --append-verify`.
- **Check-ins:** every 3 s it posts its state to `/svc/nodes/api/copies/<id>/report`, and the reply is the page's wish (`paused`, `limit` in MB/s, 1 MB = 1024 KiB as the page shows them). The master never connects to the agent, as with missions.
  - **A new limit restarts rsync,** because it can't change `--bwlimit` live. Append implies inplace, so what's copied is always in the file itself; the restart re-reads the current file's copied part on both sides for the end check, which costs no network.
  - **Progress is read from the destination's file sizes** (one `find -printf` over ssh, multiplexed with ControlMaster), so it stays right across restarts.
- **Verify:** with `--verify <md5 list>` it `md5sum -c`s the listed files on the destination once the copy is through, and reports done or failed.
- **Without the homelab** the copy carries on as last told. Stopping the agent keeps what's copied; running it again carries on.
- **State:** `copies.json` in the nodes service; the page draws it under Transfers and in the Overview tile.
- **Tests:** `nodes/tools/tests/test_copy_agent.py` runs the real agent and rsync (local folders) against a real nodes service. The page was driven in headless Chrome over CDP: Pause, a speed, Resume, done, Forget.

## Energy saving (`nodes/power.nix`, 2026-12-06)
The owner asked for both machines to darken their screen after 1 min idle and save energy whenever they aren't used, without becoming unreachable.
- **`homelab-power.service`** (root, `nodes/power/powerd.py`, stdlib) checks every 5 s:
  - input on `/dev/input/event*`;
  - the lid;
  - CPU share of all cores;
  - network bytes on every interface but lo.
- **Screen:** the backlight goes off through `bl_power` after 60 s without input or with the lid shut, whether a text console or Hyprland is showing. The next input turns it back on.
- **Power:** power-profiles-daemon `balanced` while busy, meaning input in the last 5 min, CPU over 25% or network over 1 MB/s. `power-saver` after 3 quiet minutes. Busy switches at once.
- **Nothing sleeps:** the lid is ignored by logind on both machines.
- **State:** `/run/homelab-power/state.json`. Thresholds are `POWER_*` environment variables.
- **The master's copy** lives in its NixOS config as `modules/homelab-power.nix` and `modules/homelab-power/powerd.py`. Keep it the same as the repo's.
- **node1 is built by hand,** as before: `nix build --impure path:nodes#follower` on the master, with `HOMELAB_NODE=node1`, `HOMELAB_DISK` (nodes.json), `HOMELAB_CACHE_KEY`, `HOMELAB_DESKTOP=<master's nix-config>`, `HOMELAB_MISSION=1` and `HOMELAB_WIFI_SSID`, on nodes/flake.lock.
  - Root the result in `roots/` and restart the nodes service, so its cache serves it.
  - On node1: `nix-store -r` from the master's cache, then `switch-to-configuration test`, verify, then make it the boot default.

## Installing a game on the owner's PC from a follower (`nodes/tools/`, 2026-12-04)
FitGirl releases come as *stored* RAR volumes around `setup.exe` + `fg-*.bin`. The owner's rules: don't extract anything onto the PC, never delete RAR volumes, and let the PC's CPU do the install at a priority it can change while they play. How GTA VI went (148 GB of RARs on node1 → 209 GB installed on `C:\Games`):
1. **The view:** `rarview.py mount <part01.rar> /srv/share/.views/<name>`, as the transient root unit `homelab-rarview`, run with the mission bundle's Python. It does a header CRC check on every volume and refuses compressed or encrypted entries.
2. **Gate:**
   - `cmp` against `unar -o - -i` for a few files;
   - `md5sum` of every bin through the view against `MD5/fitgirl-bins.md5`.
   - It reads at about 500 MB/s on node1.
3. **Share:** `serve-installer.sh start <view> <share> <pc ip> <password file>`:
   - smbd (`samba-4.25.1`, rooted as `roots/tools-samba`) runs from `/run`, with a runtime iptables rule for TCP 445 from that IP only;
   - **`acl allow execute always = yes`** is required: otherwise Windows gets "Access is denied" starting `setup.exe` from the `r--r--r--` view.
   - The PC's login is saved with `cmdkey /add:<ip>`.
4. **Install:**
   - Copy `install-helper.ps1` to `%LOCALAPPDATA%\homelab-install\` and start it with `Start-Process -Verb RunAs` (the owner clicks Yes on UAC).
   - It starts `setup.exe /SP- /SILENT /DIR=...` with `UseShellExecute=false` (no zone prompt).
   - Every 5 s it applies `control.txt` (`priority`, `affinity`, `eco`, `io`) to the whole process tree. Its progress is in `status.txt` and `log.txt`.
5. **Teardown:** `cmdkey /delete:<ip>`, `serve-installer.sh stop <ip>`, `fusermount3 -u` the view.

## Rules (each was learned the hard way)

1. **The server must never die from a service or manifest problem.** If the new binary crashes at startup, the bash loop exits, and nobody is at the box to restart it. Fail soft and report on the page.
2. **The Go server is standard library only** (`go 1.22` in go.mod, built with the pinned 1.26). It must build offline with the old toolchain the running loop holds.
3. **Never run a real FitGirl download as a test.** Use the fakes in `modules/fitfast/tests/`.
4. **Don't put Nix libs on `LD_LIBRARY_PATH`.** On Ubuntu/WSL, Nix's glib needs a newer glibc and Camoufox dies at launch. Only `NIX_LD_LIBRARY_PATH` is set, for nix-ld on NixOS.
5. **Treat changes to `scripts.serve` in `devenv.nix` as rare.** They need a manual restart on the box.
6. **Commit and push only when the owner asks.** Pushing `main` is what deploys, once someone presses `U`.
7. Don't `pkill -f <pattern>` from a shell whose own command line contains the pattern, because it kills itself. Use `pgrep -x` or a PID.
8. `FitFast-Downloader/` in the repo root is an untracked copy the owner made. Never commit or delete it.
9. **The root password is never stored on the server or in the repo, and never printed.** Agents reach root by SSH key; the NixOS unit holds the password in memory per session only. Root never runs a file the homelab user can still write (see "NixOS unit").
10. **Never make a system change permanent before you've verified it** (confirming an activation, or switching after a `test`). Nobody is sitting at the box.
11. **A server test that fails in the Nix sandbox stops every service.** `devenv.nix` packages `server/` with `buildGoModule`, which runs `go test` in the sandbox (not root, a build folder on the box's ext4). Every devenv service's shell needs that package, so a failing test leaves FitFast, nixos and nodes at `starting`; the page itself still runs. On 2026-12-15 a disk test passed on tmpfs (where `t.TempDir` lives on the PC: a folder's own blocks are 0) and failed on ext4 (4 KiB). Run the server tests with `TMPDIR` on a real disk too, and don't make a test hang on exact sizes the filesystem decides.

## Testing

Go isn't on the devenv shell's PATH (only the scripts use it). Use the pinned one:

```sh
S=$(grep -o '/nix/store/[^ ]*-serve-script' "$(readlink -f .devenv/profile/bin/serve)")
export PATH=$(dirname "$(grep -o '/nix/store/[^ "]*/bin/go' "$S" | head -1)"):$PATH
(cd server && CGO_ENABLED=0 GOTOOLCHAIN=local go test ./...)   # ~10s; runs the test binary as fake services
(cd client && CGO_ENABLED=0 GOTOOLCHAIN=local go test ./...)
devenv shell --no-tui --no-reload -- bash -c 'cd modules/fitfast && python -m unittest discover tests'
devenv shell --no-tui --no-reload -- bash -c 'cd modules/nixos && python -m unittest discover tests'
devenv shell --no-tui --no-reload -- bash -c 'cd modules/nodes && python -m unittest discover tests'
# its test_mission_watch runs nodes/mission/watch.sh for real and skips without jq on PATH
```

**Followers' Wi-Fi** (simulated radios, about 4 minutes; both must pass):

```sh
nix build --impure -L -f nodes/tests/wifi.nix follower stick --no-link
```

Gotchas: NixOS test VMs force `networking.wireless.enable` off (`mkVMOverride`, priority 10), so the test overrides it at priority 5. `wpa_cli` can't reach the hardened wpa_supplicant's socket there; check with `iw dev wlan1 link` and the journal.

**Rehearsing a follower install** (WSL has KVM; `nix build nixpkgs#qemu_kvm nixpkgs#OVMF.fd`):

1. **A homelab with only the nodes service.** Run a local server on 18080 with a manifest holding just that service: a temp repo whose `modules/nodes` and `nodes` are symlinks to the worktree, and `NODES_MASTER=10.0.2.100:8080`, `NODES_COUNTDOWN=20` in its env. Press Build image (`POST /svc/nodes/api/image/build`).
2. **Boot the image in QEMU.** Attach it as a USB stick (`-device usb-storage,...,bootindex=1`), next to a blank qcow2 disk of 64 GB or more on `virtio-blk-pci` with a `serial=` (it gets a by-id name). Use `-netdev user,restrict=on,guestfwd=tcp:10.0.2.100:8080-cmd:nc -N 127.0.0.1 18080,hostfwd=tcp:127.0.0.1:2222-:22`. `restrict=on` cuts the internet, so everything must come from the cache.
   - **Gotcha:** a `guestfwd` to `tcp:` takes ONE connection, and Nix's parallel downloads then hang. `cmd:` starts one `nc` per connection.
3. **Watch it.** The installer's screen is tty1, not serial: use the QEMU monitor's `screendump`. Follow the states in `/svc/nodes/api/status`. `ssh -p 2222 -i ~/.ssh/myhomelab_claude root@127.0.0.1` works on the stick and on the follower.
4. **After the install:** the stick boots again and must `hold`. Then `device_del` the stick and `system_reset`: the follower boots from its disk and reports `online`. Rehearse cancelling during the countdown, and `-drive if=pflash` with OVMF for EFI.

To try it live without touching port 8080:

```sh
go build -C server -o /tmp/hl-server . && GAMESHARE_REPO=$PWD /tmp/hl-server 18080 /tmp/hl-root
# page: http://localhost:18080/   FitFast via /svc/fitfast/...
```

**Rehearse anything that changes startup, `update.go`, `services.go` or `devenv.nix` before it ships.**

1. Make a bare clone of `main` as a fake origin, and a "box" checkout of it with `GIT_PASS=dummy` in its `.env`.
2. In the box, run `devenv shell --no-tui -- serve --cd <tmp-root>`.
3. Push the new commits to the fake origin, then `curl -XPOST localhost:8080/api/update`.
4. Check that the server comes back and services reach `running`. Also exercise:
   - a module-only change: only that service restarts;
   - a broken `homelab.json`: the service keeps running;
   - `kill -9` of the service's group: it recovers;
   - `"enabled": false`: the service stops.

That's how the first homelab rollout was verified (2026-11-10).

## Status (2026-12-03)

- The box runs the homelab from `main`. Deploys so far were `git push origin main`, then `POST /api/update` (same as `U` in gs); each came back on its own with FitFast healthy.
- A real FitGirl download (HITMAN WoA, 120 parts) has gone through the page end to end, including extraction. Tests still use only the fakes (rule 3).
- **Mirrors:** a part has `mirrors` (other hosts' copies of the same file) and `via` (the one in use). `Part.url()` is what gets resolved; `Part.source` stays the key for `state.py`, and the filename stays the same, so a switch resumes the same file. `_mark_failed` switches at once on a `DeadLinkError`, else after `MIRROR_AFTER` (3) attempts without progress; Retry resets `via`. DataNodes has no browserless path (the server checks a Turnstile token); its plugin passes the check in Camoufox and ticks the box when Turnstile asks for it. Probed and resolved live 2026-11-22 on a FitGirl part; each resolve is ~25 s.
- BuzzHeavier was verified live on 2026-11-20 against a SteamRIP file (bzzhr.to/ijvxifbx5sgh): the fast path and the Camoufox fallback both resolve it, and a run through the page checked it, downloaded at ~2.2 MB/s over 8 connections, and resumed after a pause and after a server restart. That test download was removed before it finished.
- Transfer tracking must never sit on the copy path: `/dl` relies on sendfile, so progress is read from the file offset, not by wrapping the writer.
- **Folder downloads in the page** (2026-12-03) were tested in headless Chrome 150, with the origin-private file system standing in for a picked folder (the same handle API). The scenarios:
  - the server killed mid-transfer;
  - two reloads;
  - stop and continue;
  - a file changed on the server between a stop and a continue;
  - a connection that hangs without closing (caught by the 20 s stall watchdog).

  Every file's SHA-256 matched, at ~140 MB/s on localhost. Not yet tried on the owner's Windows Chrome: Chrome may run Safe Browsing on executables written this way, and a file it refuses shows as failed, with a direct download link.
  - **Gotchas:**
    - A file being written lives in a swap copy until `close()`. The page closes open files on `pagehide`, so a reload keeps them.
    - From `pagehide` on, it doesn't save job state: unloading makes the file calls fail.
    - Resuming copies the partial file into the swap first (`keepExistingData`), so the stall clock only runs while waiting on the network.
- The box is NixOS (host `dumbledoor`, 7.4 GB RAM, 8 cores). Camoufox runs on it: a DataNodes resolve, which needs the browser, worked there on 2026-11-30 (38 s).
- **Its live config is `/home/dumbledoor/Desktop/nix-config`**: a flake in a git repo (origin `github:walywest/myconfig`), usually with uncommitted changes, which the owner builds with `sudo nixos-rebuild switch --flake .`. **`/etc/nixos` is a stale copy** from early 2026 that nothing builds from; never build it (a switch from it would roll the system back months). The unit's `NIXOS_ADMIN_CONFIG` (in `homelab.json`) points at the live one, rebuilds pass `--flake <dir>#<hostname>`, new files get `git add --intent-to-add` (a flake only sees tracked files), and `flake.lock` is chowned back to the repo's owner after Nix rewrites it as root.
- Lessons from the first rebuild through the unit (2026-12-01):
  - An open interactive `devenv shell` (with its default reload) keeps a Nix daemon worker holding the store's shared lock. A Nix upgrade that needs the store exclusively then waits forever with no output. Find it with `/proc/locks` on `/nix/var/nix/db/big-lock`; killing that idle worker is safe. Services started as `devenv shell -- <cmd>` don't linger; the homelab service uses `--no-reload`.
  - With no swap, compiling something big (there, an outdated devenv pinned by the stale copy, building Nix from source) got the build OOM-killed after 2 h. Check a dry-build's "will be built" list for compilers' worth of work before switching.
- The box's system as of 2026-12-01:
  - **Version:** generation 55, NixOS 26.11 "Zokor", stable branch (it was on `nixos-unstable` before).
  - **5 AM upgrade:** `system.autoUpgrade` updates nixpkgs and home-manager daily at 05:00, rebuilds the live flake and switches; it reboots only between 04:55 and 06:00, when the kernel changed. Logs: `journalctl -u nixos-upgrade`.
  - **Memory:** zram swap of 3.7 GB.
  - **Homelab:** `homelab.service` (took over from the hand-started one on 2026-12-01).
  - **SSH:** key-only.
  - **The owner's config repo:** these changes are committed there as `075f1a0` (local, not pushed to GitHub).
- The NixOS unit's auto-rollback was exercised for real on 2026-12-01: three switches, each verified and then confirmed.
- **Disk space on the box** (2026-12-03): `/nix/store` was 47 GB on a 256 GB disk at 96%.
  - The running system needs 16.5 GiB (the desktop and dev stack). Generations 53–55 held 15.4 GiB on their own.
  - With the owner's approval, deleting them and a GC freed 20.3 GiB, leaving 33 GB free. Generations 56 and 57 stay.
  - A weekly `nix.gc --delete-older-than 7d` already sits in the owner's `modules/nix.nix`. It would have caught those generations later: each was still current or recent at the last weekly run.
- **Followers, phase 1** (2026-12-03), rehearsed in QEMU on WSL as described under Testing. Both machines had no internet, so everything came through the master's cache.
  - **BIOS** (SeaBIOS, node1): hello → build (11 s) → countdown → partition, copy 2.2 GB (about 25 s) and bootloader. That's about 1 min after the countdown.
    - With the stick still in, it held. Booted from its disk, it reported `online`.
    - Checked over SSH: no failed units, `/srv/share` exported to the master only, a 2.5 GB store, the GC, optimise and hello timers, key-only SSH, sleep masked. Turned off, it showed `offline` after 3 min.
  - **EFI** (OVMF, node2): Cancel during the countdown stopped it, with nothing on the disk. Retry installed it, and it booted from its disk through `\EFI\BOOT\BOOTX64.EFI`.
  - **Failures:** an install whose copy failed reported the step. On the next boot the stick held until Retry.
  - **Not yet:**
    - real hardware;
    - writing a real stick: `usb_write` is tested only with fake `dd`, `findmnt` and `umount` (its checks were dry-run read-only on the box's stick), so the first real stick should be written with the owner there;
    - Wi-Fi on real hardware (rehearsed with simulated radios only);
    - building the image on the box itself, the first time with `flake:nixpkgs`;
    - phase 2 (mounting and pooling).
- Ideas that weren't asked for: a gs FitFast pane (the owner chose the page instead), and auth for any internet exposure (the owner said LAN only "for now").
