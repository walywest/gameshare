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
  folders.go       GET /zip (folder as a stored zip, streamed; skip=archives for extracted files only),
                   POST /api/archives/delete (RAR volumes only), POST /api/extracted/delete (all but the download)
  web.go, web/     the homelab page (single embedded index.html, vanilla JS, no CDN). Folder downloads
                   ("folder downloads" in index.html) write into a picked folder with the File System Access API
  preflight.go     disk/NIC checks printed at startup
client/            gs: Bubble Tea TUI for transfers (runs in WSL). Its only homelab link is `U` (update)
modules/fitfast/   FitFast downloader (Python), imported with git subtree (history kept)
  app/manager.py   headless server-side download engine (queue, aria2, retries, extract)
  app/hosts.py     one plugin per file host (FuckingFast, BuzzHeavier, DataNodes): fast resolve, browser steps
  app/scraper.py   FitGirl pages: FuckingFast and DataNodes links, paired by file name (pair_mirrors)
  app/resolver.py  shared: errors, curl_cffi session, filename helpers, the Camoufox driver
  app/web.py       HTTP API: /api/status, /api/downloads*, /api/jobs* (link grabber / check)
  app/tui.py       LEGACY Textual UI. Kept for reference; nothing runs it. Don't extend it
  tests/           unittest: manager (fake aria2 + resolver), hosts and link grabber (canned pages)
modules/nixos/     NixOS admin unit (Python, stdlib only): the box's OS, gated by the root password
  admin/root.py    run a command as root: su (root's password) or sudo, typed into a pty
  admin/system.py  facts, /etc/nixos files (+ backups), generations, root jobs as systemd units, auto-rollback
  admin/server.py  HTTP API on 127.0.0.1:8790 (/svc/nixos/), sessions, lockout, audit log
  nixosctl.py      CLI client for the API: how an agent drives the box (see "NixOS unit" below)
  tests/           unittest with fake su/sudo/systemd-run/profiles; nothing touches the real system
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
  - **Link grabber:** a job (`/api/jobs`) resolves each link and, for hosts with `probe`, asks for one byte to learn the exact size. `POST /api/downloads` with `job`, `sources` and `title` queues the picked links as a package; with `text` of links that carry no filenames, it runs a job with `autostart` and queues once checked.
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

## Testing

Go isn't on the devenv shell's PATH (only the scripts use it). Use the pinned one:

```sh
S=$(grep -o '/nix/store/[^ ]*-serve-script' "$(readlink -f .devenv/profile/bin/serve)")
export PATH=$(dirname "$(grep -o '/nix/store/[^ "]*/bin/go' "$S" | head -1)"):$PATH
(cd server && CGO_ENABLED=0 GOTOOLCHAIN=local go test ./...)   # ~10s; runs the test binary as fake services
(cd client && CGO_ENABLED=0 GOTOOLCHAIN=local go test ./...)
devenv shell --no-tui --no-reload -- bash -c 'cd modules/fitfast && python -m unittest discover tests'
devenv shell --no-tui --no-reload -- bash -c 'cd modules/nixos && python -m unittest discover tests'
```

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

## Status (2026-12-01)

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
- Ideas that weren't asked for: a gs FitFast pane (the owner chose the page instead), and auth for any internet exposure (the owner said LAN only "for now").
