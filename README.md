# MyHomeLab

Moves huge game files over the LAN with transfers that always resume, and runs the homelab's other services. A small Go server (`server/`) runs on the Linux laptop, and a terminal client (`client/`) runs in WSL. Both are set up with [devenv](https://devenv.sh), from one `devenv.nix` at the repo root. With [direnv](https://direnv.net), run `direnv allow` once in the repo and the devenv shell loads by itself whenever you `cd` into it; otherwise use `devenv shell`.

## Usage

On the laptop:

```sh
devenv shell
serve /srv/games     # or plain `serve` to share ./games
```

`serve` prints its URLs. The port needs to be open on the laptop's firewall.

On the homelab box itself (NixOS), it doesn't need starting by hand: it's the systemd service `homelab.service` from the box's NixOS config, started at boot. While a `serve` you started by hand holds port 8080, the service waits it out instead of fighting it.

In WSL:

```sh
devenv shell
gs http://192.168.1.11:8080
```

`gs` compiles the first time you run it, so the laptop never builds it unless you run it there. It rebuilds by itself when `client/` changes.

`gs` remembers the server, so after the first run plain `gs` is enough. Downloads go to `~/Downloads/GameShare`; use `-d <folder>` to change that.

## Speed check

Speed is the point of this tool, so both ends test themselves before they start.

**`serve`** takes about 2 seconds and checks what the laptop can see alone: the speed of the shared folder's disk, whether Ethernet is up and what speed it negotiated, and free space. It prints alerts but always starts, because a server may have nobody watching it. It can't measure real throughput, which takes both ends.

**`gs`** then times every stage, in about 10 seconds:

| Direction | Stages, in order                              |
| --------- | --------------------------------------------- |
| Download  | Server disk read, network, local disk write   |
| Upload    | Local disk read, network, server disk write   |

A transfer is only as fast as its slowest stage, so `gs` prints that stage for each direction. The network tests use memory, not disk, so they measure the link alone. Disk tests write a temporary file, flush it, and read it back with the page cache dropped.

An **ALERT** means something is holding transfers back, and `gs` waits for Enter before continuing: a network under 100 MB/s, or a disk slower than the network. A **note** is worth knowing but doesn't stop anything: high latency, a disk with little headroom, or a download folder on `/mnt`.

If the server can't be reached, the check is skipped and `gs` starts anyway, so queued transfers can still resume. Use `gs -no-check` to skip it, or `gs -check` to run only the check. `-get` and `-put` don't run it.

## Keys

Press `?` in `gs` for this list. The footer always shows the keys for the pane you're in.

| Pane  | Key                     | Action                                     |
| ----- | ----------------------- | ------------------------------------------ |
| Both  | `tab`                   | Switch between files and queue             |
| Both  | `↑` `↓` / `k` `j`       | Move                                       |
| Both  | `pgup` `pgdn`           | Move a page (also `ctrl+u`, `ctrl+d`)      |
| Both  | `home` `end` / `g` `G`  | Jump to the top or bottom                  |
| Both  | `u`                     | Type or drop paths to upload               |
| Both  | `c`                     | Clear finished items                       |
| Both  | `U`                     | Update the server from GitHub, after a `y` to confirm. Needs CD mode |
| Both  | `?`                     | Show all keys                              |
| Both  | `q`                     | Quit. The queue resumes on the next run    |
| Files | `enter` `→` `l`         | Open a folder                              |
| Files | `←` `h` `backspace`     | Go up, with the folder you left selected. `~` goes to the top |
| Files | `d`                     | Download the selected file or folder       |
| Files | `a`                     | Download everything in this folder         |
| Files | `/`                     | Filter this folder by name. `esc` clears it |
| Files | `x` / `delete`          | Delete from the server, after a `y` to confirm |
| Files | `r`                     | Refresh                                    |
| Queue | `space`                 | Pause or resume                            |
| Queue | `n`                     | Run this item next                         |
| Queue | `x` / `delete`          | Remove from the queue. Its partial file stays, so adding it again resumes |
| Queue | `o` / `enter`           | Show the item's folder in the file list    |

In the file list, `↓` and `↑` mark files and folders with transfers still to finish. Below 80 columns only one pane shows at a time; `tab` switches.

To upload, drag files or folders from Explorer onto the terminal. They go to the folder open in the Files pane. If a drop doesn't register, press `u` first, then drop and press Enter. `C:\...` paths are converted to `/mnt/c/...`.

Without the UI: `gs -get game/folder` and `gs -put /path -into game`.

## Homelab page and services

The server serves a page at `http://<server>:8080/` that brings everything together. A sidebar (a row of tabs on a phone) switches between its pages, and the address bar keeps the one open (`/#/downloads`), so a page can be bookmarked. The sidebar marks what needs a look: a failed download, a follower offline, a service down, a NixOS change waiting for **Keep it** (that one also shows at the top of every page).

- **Overview**: one card per page with what matters now: free space, what's moving, downloads, followers online, services, and the NixOS generation. Each card opens its page.

- **Storage**: where the space on the share's disk goes. All of it, not just the share: hidden folders, games, apps' data, caches, the Nix store.
  - **The bar** splits what's used by kind: shared files, PC migration copies, games and apps, caches, other files in your home, the system. **Not readable here** is space in folders only root can read, which the scan can't measure; they're named under it.
  - **Biggest things on the disk** lists the largest items by name (a Steam game by its title, an app's data, an old Camoufox), each with what it is and its path.
  - **Browse the disk** goes folder by folder from the top (`/#/storage/home/<user>`), largest first.
  - **Delete** (or **Uninstall** for a Steam game) sits wherever deleting is safe. Everywhere else the row says why it stays. Only what the homelab's user owns, in its home or the share, can go. Never the homelab's code or its services' state, Steam or Flatpak themselves, keys, a folder with a git repository in it, the Camoufox FitFast uses, or anything named GTA VI. Uninstalling a Steam game also removes Steam's manifest and shader cache for it; its saves stay. For the Nix store, **Clean up** opens the NixOS page.
  - A scan walks the whole disk at idle priority (about 80 s on the box). It runs when Storage opens and the last scan is over 15 minutes old, after a delete, or on **Scan again**. The page shows the last one meanwhile (`GET /api/disk?path=`, `POST /api/disk/scan`, `POST /api/disk/delete?path=`).
  - Below: unfinished uploads kept for resuming, and the folders still holding `.rar` archives (`GET /api/storage`).
- **Transfers**: every upload and download moving through the server right now, with progress, speed, ETA and the client's address (`GET /api/transfers`). gs's queue lives on the WSL machine, so items waiting there show up once they start.
  - **Copies onto followers** show here too, with Pause/Resume and a speed limit. Start one with `nodes/tools/copy-agent.py` on the machine that has the files, for example:

    ```sh
    systemd-run --user --unit=copy-mygame python3 nodes/tools/copy-agent.py --id mygame --title "My game onto node1" \
      --limit 20 --verify list.md5 "/mnt/c/Games/My Game/" "node1:/srv/share/Games/My Game/"
    ```

    The page's changes reach it within a few seconds.
- **Files**: browse the share, download files or whole folders, delete, and upload files or folders (with the buttons, or by dropping them on the box). The address bar keeps the folder (`/#/files/Game/sub`; old `/#/Game/sub` links still work).
  - Browser uploads use the same resumable protocol as gs, so uploading a file again after a drop carries on where it stopped. Names starting with a dot are skipped.
  - **A folder downloads as itself**, file by file, into a folder you pick on this computer (Chrome or Edge). It lands as `<picked folder>/<folder name>`; pick a folder of that name to finish an earlier download into it. The job shows under Transfers and survives:
    - a dropped connection or a server restart: it waits for the server, then carries on. A connection that sends nothing for 20 s counts as dropped;
    - a reload or a closed tab: the job is kept in the browser, and it carries on when the page opens again (or with **Continue** if the browser asks for the folder again);
    - **Stop**, then **Continue**.

    Files already there at full size are skipped, and half-done ones continue with a Range request on `GET /dl`. A file that changed on the server since the job started is fetched from the start.
  - **One-time browser setting.** Browsers only let a page write into a folder over https or on localhost, and this page is plain http. In Chrome open `chrome://flags/#unsafely-treat-insecure-origin-as-secure` (Edge: `edge://flags/...`), add `http://192.168.1.11:8080`, enable it and relaunch. Until then, Download shows these steps and offers the `.zip`.
  - **as .zip** (`GET /zip?path=`) works in any browser: one `.zip` built on the fly, with files stored rather than compressed, so it runs at network speed. It can't resume after a drop.
- **Deleting `.rar` archives**: once a game is extracted its RAR volumes are dead weight the size of the game. **Delete** next to a folder in Storage, **Delete .rar archives here** in Files, or the button on a finished FitFast game removes only the `.rar` / `.rNN` volumes under that folder (`POST /api/archives/delete?path=`). Games FitFast extracted are marked as such. The server refuses while FitFast is still downloading or extracting there.
- **Extracted files**: in a folder that holds `.rar` volumes, everything else is what was extracted from them, apart from aria2's `.aria2` resume files and dotfiles such as FitFast's `.fitfast.json`. A finished FitFast game, and Files when you're in such a folder, offer:
  - **Download extracted**: the folder without the `.rar` volumes, downloaded as a folder like any other (`GET /api/tree?path=…&skip=archives`, or `GET /zip?path=…&skip=archives` for the `.zip`). On a game whose archives are already deleted, that's the whole game.
  - **Delete extracted files** (`POST /api/extracted/delete?path=`): removes them and keeps the download, so the archives can be extracted again. It only takes a folder with `.rar` volumes directly in it, because without them nothing tells extracted files from the game. After it, the archives no longer show as extracted, so deleting them warns you.
- **Services**: what's running, its health, PID, uptime and restarts, its log, and a **Restart** button.
- **Pull & reconcile**: the same update as `U` in gs (see CD mode), with what changed.
- **Downloads**: a download manager in the spirit of JDownloader, run by the FitFast service, that gets past Cloudflare on its own: a Chrome TLS fingerprint first (about a second per link), and the Camoufox stealth browser when that's refused. It takes FitGirl pages and links on FuckingFast, DataNodes and BuzzHeavier (`buzzheavier.com`, `bzzhr.to`). Paste links, or any text with links in it; links on other hosts are left out and named.
  - **Check links** is the link grabber: each file's name, host, exact size (BuzzHeavier) and whether it's online. Untick what you don't want, name the package (the folder it lands in), and **Start download**. **Copy direct links** hands the signed links to another downloader instead.
  - **Download now** skips the review. FitGirl links queue at once; others are checked first and then start by themselves.
  - Packages download on the server into `FitFast/<package>/` in the share, one at a time with their files in parallel, then extract. Pull them to WSL with gs, or download them from Files. They resume across pauses and server restarts.
  - BuzzHeavier caps each connection at about 350 KB/s, so its files download over 8 connections (about 2 MB/s measured). FuckingFast files use one, which is all its CDN handles.
  - **Schedule:** tick it to paint the hours a download may run in on a 24 h strip (Casablanca time), or to start it after a delay. It starts and stops by itself, with the page closed, and carries on where it was. A download whose hours are open goes ahead of the others. The **Schedule** button on its card changes that later, and ends a pause. Pausing by hand afterwards keeps it paused, whatever its hours. Extracting can run outside the hours. Not for downloads sent to a follower yet.
  - **Any web page:** paste its address and press **Check links** to pick from the supported links on it. It reads public pages only; one behind a login or a captcha needs its links pasted.
  - Pixeldrain links (`pixeldrain.com/u/...`) resolve through its public API. Its free transfer limit was 6 GB per address when checked (2026-12-24).
  - FitGirl lists every part on FuckingFast and on DataNodes. FuckingFast comes first (it resolves in under a second); a part whose FuckingFast file is gone, or that fails 3 times without progress, switches to its DataNodes copy and carries on with the same file. A page with only DataNodes links uses those. DataNodes needs the stealth browser for each file (a Turnstile check and a 5 s wait, about 30 s), so it's the fallback rather than the first choice. A part's host shows in its game's Parts list, marked (fallback) when it switched; Retry tries FuckingFast first again. Pasting both of a game's link lists pairs them up the same way.
  - **Game updates** (the **Game updates** box, on by default): a FitGirl page's "Game Updates" are kept on the game's card, in the page's order with its "or" and "and then". Updates on a supported host download after the repack into `FitFast/<game>/Updates/<update>/` and are extracted there, never mixed with the repack's archives. Apply them over the installed game yourself. Updates behind a link protector (filecrypt.cc, keeplinks) show **needs links**: open them in your browser with **Open on filecrypt.cc**, solve its check, and give their links to **Paste its links**. They download only if those links are on FuckingFast, BuzzHeavier or DataNodes. FitFast never gets past a link protector by itself.
  - Finished games' pages are read again every 12 hours (**Check for updates** does it now): a new update downloads the same way, and a page whose files are all new says a newer repack is out, without downloading over the old one. A new download whose folder already holds another repack's files of the same names goes into a new folder.
- **NixOS**: manage the server's operating system (the `nixos` service). It shows the NixOS version, the running, booted and next-boot generations, and the free space in `/nix`. Everything else needs the **root password**: it unlocks a session that stays in the unit's memory until you lock it or leave it 30 minutes, and it's never written anywhere. Five wrong passwords in 10 minutes lock unlocking for 10 minutes. Then:
  - **Configuration**: browse and edit the system's config folder: `/etc/nixos`, or the one `NIXOS_ADMIN_CONFIG` names in `homelab.json` (here the flake in `~/Desktop/nix-config`; rebuilds then pass `--flake <folder>#<hostname>`, and new files are added to git so the flake sees them). Saving checks a `.nix` file parses (`nix-instantiate --parse`; **Save anyway** is offered), keeps the previous version under **Earlier version** (restorable), and shows the diff.
  - **Rebuild**: Dry build, Build, Test, Switch and Boot (`nixos-rebuild`), optionally with `--upgrade`, and **Update channels** (or **Update flake inputs** for a flake config).
  - **Auto-rollback**: Switch, Test and switching generation go back to the previous generation by themselves 3 minutes later unless you press **Keep it**. A config that cuts the network, so that nobody can press it, puts itself back.
  - **Generations**: switch to any of them, roll back to the previous one, delete old ones; the running, booted and next-boot ones can't be deleted. **Collect garbage** (optionally deleting generations older than N days first) and **Optimise the store**.
  - **Root console**: run any command as root and see its output.
  - Everything that takes time runs as a root systemd unit, so a homelab restart or a closed page doesn't cut a rebuild off halfway. Its log stays under **Jobs**.
  - The same API is scriptable with `nixosctl` in the devenv shell (`unlock`, `status`, `cat`, `put`, `rebuild switch --follow`, `confirm`, `gens`, `gc`, `run`...). `nixosctl unlock` asks for the root password without showing it and keeps only a session token in `~/.cache/myhomelab/nixos-token`; the password isn't stored anywhere.
  - The homelab itself still has no login: anyone on the LAN can open the page, but nothing past the status without the root password. The password crosses the LAN in plain HTTP when you unlock, like everything else here, so keep the homelab off the internet.
- **Followers**: other machines on the same network that lend their disks to the homelab (the `nodes` service). For now each one installs itself and offers its disk to this server; pooling those disks into the share comes next.
  - **Build the image** makes the follower stick: a NixOS USB image (about 1.5 GB) that knows this server's address. It needs 8 GB free in `/nix`, and its first build fetches what a follower is made of.
  - Plug a USB stick into this server and press **Erase and write**. The page shows what's on the stick first (its label, filesystem and how much is used), since writing erases it. It runs as root, so unlock NixOS first. It only writes to a whole USB disk. The server's desktop mounts every stick plugged in; the write unmounts that itself, but refuses a stick mounted anywhere else, used as swap, or holding encryption or LVM. Afterwards it reads the stick back and compares it with the image, so a failing stick shows up here and not at the new machine.
  - Or **Download .iso** and write it on any computer: balenaEtcher, or Rufus in DD image mode (Rufus's ISO mode copies files instead, and NixOS can't start from that).
  - The stick starts through UEFI, so legacy/CSM boot can stay off. **Secure Boot must be off**: NixOS's boot loader isn't signed for it, and a firmware that refuses it often just goes back to its boot menu when you pick the stick. The follower needs it off too.
  - **Wi-Fi**: a machine without a cable joins the Wi-Fi set under the image (**Set Wi-Fi**), and so does the follower it becomes. Change it, then **Rebuild** and write the stick again (the image card says when it's out of date). The password goes onto the stick, so anyone on the LAN who downloads the `.iso` can read it, and onto each follower's disk (`/etc/homelab-wifi.secrets`); never into git, and never into the follower's system or the package cache. On the server it's in `<share>/.nodes/wifi.json` (0600). WPA2-Personal only (a mixed WPA2/WPA3 network works too). A Wi-Fi card that needs a closed-source driver (some Broadcom ones) won't work.
  - Boot the new machine from the stick, connected to this network by cable or by the Wi-Fi above. It finds the homelab and picks its largest internal disk (32 GB or more, never a USB one). The server builds that machine's system and names it (`node1`, `node2`...). The stick then shows the disk it will erase and counts down 60 s: any key on the machine, or **Cancel install** on the page, stops it with nothing erased. After that it partitions the disk, copies the system from this server over the LAN (nothing comes from the internet), installs the bootloader and restarts as a follower. Take the stick out then.
  - A follower runs NixOS without a desktop (about 2.5 GB), SSH with keys only, a 20 GB system partition and the rest of the disk at `/srv/share`, shared over NFS with this server only. It never sleeps, so a laptop can run with its lid shut. Weekly, it deletes generations older than a week. It reports in every minute: the page shows it online with its data disk's free space, or offline after 3 minutes without news.
  - Booting the stick again on a follower does nothing, and so does booting it on a machine whose install was cut short, until you press **Retry**. **Forget** stops tracking a machine; the stick would then install it afresh.
  - The package cache that followers install from (`/svc/nodes/cache`) serves only what the stick and the followers are made of, not the rest of this server's store.

### Declaring services

`homelab.json` at the repo root is the desired state, like a Kubernetes manifest. The server keeps reality in line with it, checking every 5 seconds:

- a declared service that isn't running is started;
- one whose entry in `homelab.json`, or any file under its `watch` paths in git, changed is restarted;
- one that crashes is restarted, with a backoff from 2 seconds up to 5 minutes. After three quick crashes in a row it shows as `crashloop`, but it keeps being retried;
- one whose `health` check fails for 30 seconds is restarted;
- one that's removed, or set to `"enabled": false`, is stopped.

```json
{
  "services": {
    "fitfast": {
      "title": "FitFast downloader",
      "dir": "modules/fitfast",
      "run": ["python", "fitfast_web.py", "--host", "127.0.0.1", "--port", "8787"],
      "env": { "FITFAST_ROOT": "${ROOT}", "PYTHONUNBUFFERED": "1" },
      "devenv": true,
      "port": 8787,
      "health": "/api/status",
      "busy": "/api/downloads/busy",
      "watch": ["modules/fitfast", "devenv.nix", "devenv.yaml", "devenv.lock"]
    }
  }
}
```

| Field | Meaning |
| ----- | ------- |
| `dir`, `run` | Folder in the repo, and the command to run there |
| `env` | Extra environment. `${ROOT}` is the shared folder, `${REPO}` the repo |
| `devenv` | Run inside the repo's `devenv shell`, so it gets the packages `devenv.nix` declares, current as of its last start |
| `port`, `health` | Where it listens on 127.0.0.1, and a path that answers 200 when healthy. The page and API reach it at `/svc/<name>/` |
| `busy` | A path listing folders in the share it's writing into. Deleting those from gs is refused |
| `watch` | Repo paths whose change restarts it. Defaults to `dir` |
| `startupSeconds` | How long a new process may fail its health check. Defaults to 20 minutes with `devenv`, since the first start builds the environment, and 1 minute without |
| `enabled` | `false` stops it but keeps it listed |

A service never takes the server down. When `homelab.json` doesn't parse, the last good version stays in force and the page shows the error. A service that won't start shows its error and log on the page. Services stop cleanly when the server stops or restarts.

The server runs services only when it knows its repo, which `serve` tells it. The first start of a `devenv` service builds its environment, so it shows as `starting` for a few minutes. FitFast also fetches its ~1 GB stealth browser in the background the first time, and resolves links without the browser meanwhile.

## CD mode

Start the server with `serve --cd [folder]` and you can update everything from GitHub: press `U` in gs and then `y`, or press **Pull & reconcile** on the page. The server runs `git pull --ff-only` in its repo, and then:

- if anything under `server/` changed and still builds, it stops the services and restarts on the new code, which starts them again. Transfers reconnect by themselves. A broken build leaves the old server running;
- otherwise it reconciles straight away: the services the pull changed restart, new ones start and removed ones stop. The server itself keeps running.

gs and the page show what happened: already up to date, the services the pull restarted, started or stopped, restarting, or pulled but doesn't build.

Services run in a fresh `devenv shell`, so a pull that changes `devenv.nix` reaches them when they restart. The one exception is the `serve` script itself, which keeps running the version it started with: when a pull changes it, gs and the page say to restart `serve` by hand.

The pull authenticates with `GIT_PASS` from `.env` at the repo root, or in `server/`, on the server. It's read on every update. `GIT_PASS` must be a GitHub personal access token with read access to the repo, because GitHub refuses account passwords for git. `GIT_USER` is optional. `.env` is gitignored.

git never prompts during an update. Without `GIT_PASS` the update stops with an error that names the files it checked. GitHub is always reached over HTTPS, even if the server's checkout was cloned over SSH.

```sh
GIT_PASS=github_pat_...
```

In CD mode, `serve` builds the server from `server/` with Go instead of using the devenv package, then rebuilds it after each update. A pull fails rather than merging if the server's checkout has local commits or edits that clash.

## Resuming

- **Network trouble never fails a transfer.** A dropped connection, a stall of 20 seconds, or a server restart all lead to reconnecting from the last byte, indefinitely.
- **The queue is on disk.** It survives quitting, `kill -9` and rebooting, and `gs` carries on when started again.
- **Downloads** write to `<name>.part` and are renamed when complete, so a file with its final name is always whole. Each resume re-reads the last 1 MB and compares it with the server. If it differs, or the server's file changed, that file starts over.
- **Folders** transfer file by file, so each file resumes on its own.
- **Uploads** keep partial data in `.uploads` on the server until they finish. Abandoned ones stay there until you delete them.
- **Failed** means something a retry can't fix alone, such as a full disk. Fix it and press `space`.

Files are matched by size and modified time, not by checksum, so a file that's already complete is skipped straight away.

## The queue

- Smaller items go first, so one huge file doesn't hold up the rest.
- Per direction, one item of 256 MB or more runs at a time, alongside up to four smaller ones.

## Speed

Gigabit Ethernet tops out around 117 MB/s, and the network has to stay the slowest part. Measured through `gs` on one machine with no network involved:

| Path                  | Speed     |
| --------------------- | --------- |
| Download to WSL disk  | 285 MB/s  |
| Download to `/mnt/c`  | 165 MB/s  |
| Upload from WSL disk  | 523 MB/s  |
| Upload from `/mnt/c`  | 199 MB/s  |

`/mnt/c` goes through WSL's slower 9p bridge. It clears gigabit but would be the bottleneck on a faster link, so the WSL disk is the default. The speed check's `/mnt/c` read can read a little high, because Windows may have cached its test file.

A rate stuck near 12 MB/s means the link is running at 100 Mbps. Check the cable and the adapter's Speed & Duplex setting, which should be Auto Negotiation.

## Security

Plain HTTP and no auth, on purpose: this is for the LAN only. Anyone who can reach the port can read, upload and delete files, start and stop downloads, and restart services, so don't forward it to the internet. Services listen on 127.0.0.1 only and are reached through the server. Requests can't leave the shared folder and dotfiles aren't served. Deleting refuses the shared folder itself and anything an upload is still writing into. In CD mode, anyone who can reach the port can also make the server pull and restart. They can only pull what's already on GitHub, and only what `homelab.json` there declares runs.

## Changing the code

Server tests run the test binary as a fake service, and FitFast's manager has its own tests: `cd modules/fitfast && python -m unittest discover tests`, inside `devenv shell`.

FitFast came in with `git subtree`, so its history is in this repo. Its Textual TUI (`fitfast_tui.py`) is kept but is legacy; the page replaces it.

devenv can miss edits in `server/` and keep running the old build. After changing it, enter the shell with:

```sh
devenv shell --refresh-eval-cache
```
