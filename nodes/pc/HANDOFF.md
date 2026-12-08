# PC migration: Windows 11 → CachyOS (handoff)

Read this first if you pick the migration up in a new session. State as of 2026-12-08 ~11:45 CET.

## The machine
- PC: Ryzen 5600X, RTX 5060, 32 GB, 1 TB NVMe, MSI B550M PRO-VDH, wired Realtek, MAC fc:9d:05:21:89:7c, 192.168.1.4.
- Windows user `pc`; WSL Ubuntu user `albus`. Keyboard US, time zone Europe/Paris, locale en-US.
- New OS user: `albus` (same as WSL, so restored paths work). Password: hash only, `<share>/.pc/password.hash` (root 600).

## Decisions (owner)
- Today, not overnight. Whole-disk wipe, **no NTFS shrink**.
- Games kept: only FC 27 + The Witcher 3 (C:\Games), parked on the homelab during the wipe, back into a `games` partition.
  Zomboid comes with Downloads. HITMAN, Steam games and Civ VI are not kept.
- Essentials: all of WSL home, both Downloads, all pictures/videos, Documents etc. Not VirtualBox VMs. Not encrypted.
  Small items on the homelab (`<share>/.migration`), big ones on the phone (`phone1`, WebDAV, `internal/migration`).
- Windows may be deleted only once the games and every essential are verified safe (the scripts check this).
- GPU driver and GPU apps from pacman (CachyOS), never Nix. Never raise power profiles. FanControl profile kept
  (in Documents and `<share>/.migration/fancontrol`); BIOS fan curves are the owner's to set.
- Homelab ext4 reserve lowered to 1 % (owner OK) for space. 7 Days To Die (Linux) on the homelab stays.

## Where things are
- Code (branch `worktree-migration-archive`, not merged): `nodes/tools/archive-agent.py` (copy agent),
  `nodes/pc-stick.nix` + `nodes/flake.nix` (the stick), `nodes/pc/watch.sh` (homelab watcher),
  `nodes/pc/build-image.sh` + `image-inside.sh` (system image), `nodes/pc/run.sh` (the install, driven from the homelab),
  `nodes/pc/dotfiles/` (Hyprland, waybar, kitty, rofi, swaync).
- Homelab `/var/lib/homelab-pc/` (root 700): watch.sh, run.sh, mode (`probe` = boot test only, `armed` = install),
  stick host key + id, logs (watch.log, image.log, run.log), backups.
- Unit `pc-stick-watch` on the homelab (transient, Restart=always).
- `<share>` = /home/dumbledoor/gameshare/games. `.pc/`: system.tar.zst (+.sha256, packages.txt), password.hash,
  games/ (FC 27 + Witcher archives + manifest.json). `.migration/`: essentials manifest + homelab archives.
- On the PC (WSL): `/home/albus/.local/share/pc-migration/` (items.json, games.json, archive-agent.py);
  user units `pc-essentials-boot` (essentials) and `pc-games` (games); a hidden `wsl.exe sleep infinity` keeps WSL up.
- The stick: SanDisk Cruzer Blade, written and verified with the pc-stick ISO (gcroot `/nix/var/nix/gcroots/homelab-pc/pc-stick`).

## Done (12:40)
- Image built (3.9 GB, 747 packages). Games: FC 27 safe; Witcher via `games-copy.sh` (unit `pc-games-fast`).
- run.sh rehearsed in QEMU with the real image, green: installed disk boots alone, CachyOS 7.3.8,
  system running, no failed units. run.sh, watch.sh, dotfiles and items.json are on the homelab.

## Done (14:40): every copy safe, final check ALL GREEN
- Plan: 21 items to restore (14 phone, 5 homelab, 2 games). `.migration` 19 items 66.4 GiB, games 126 GiB.
  System image checksum OK, password hash present. Check script: run.sh's preflight minus the PC
  (`PC_SOURCE_ONLY=1 . run.sh`, `plan`, image sha256, password hash).
- Phone copies: rclone rcat spools to the homelab's /tmp (filled its disk); the agent now streams with
  `--curl-put`. The phone takes ~39 MiB/s in all (its Wi-Fi), read back 38 MiB/s.
- WSL folders packed on the PC (`--pack-here`); Windows Videos/Downloads sent raw (`--raw`, same
  `.tar.zst` name). Restore and check unpack with `zstd -dcqf`, which passes a raw tar through.
- Browser profiles: the morning copy (Chrome was open then); the owner chose no re-send.
  Chrome password exports: item `win-passwords` (homelab) → `~/Windows/Documents/`; import into
  Chrome on CachyOS, then delete the CSVs.

## Steps left (in order)
1. (done) Copies.
2. (done) Final check.
3. Owner confirms right before arming (confirm-before-deleting).
4. Arm: `ssh homelab 'echo armed > /var/lib/homelab-pc/mode'`.
5. Owner: stick in the PC, reboot into the BIOS (Del): Secure Boot **Disabled**, Boot Option #1 = the SanDisk,
   F10. The stick boots, the homelab finds it and runs run.sh. Follow `ssh homelab tail -f /var/lib/homelab-pc/run.log`.
6. After the reboot into CachyOS the homelab restores the phone items (slow, Wi-Fi), then logs "all restored".
7. Later: remove the stick; home-manager/Nix config; Linux fan control (nct6687d + CoolerControl) from the FanControl curves.

## If it goes wrong
- Before the wipe, any failed check sends the PC back to Windows untouched (BootNext Windows Boot Manager).
- The GPT and old EFI partition are backed up to `/var/lib/homelab-pc/backup/` before the wipe.
- Everything that was on the PC is in `<share>/.migration`, `<share>/.pc/games` and on the phone until the owner says otherwise.
