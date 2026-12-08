#!/usr/bin/env bash
# Runs inside a throwaway Arch Linux container on the homelab (build-image.sh starts it).
# Installs the PC's CachyOS system into /w/root from the homelab's package cache (/pkgs),
# using the exact repo databases that cache was downloaded against (/syncdb), so nothing
# is fetched for the PC itself. Every package's signature is checked (the databases carry
# them). Then it configures the system and packs it as /w/out/system.tar.zst.
# What is per machine (disk layout, user, password, host key, bootloader entries) is left
# to night.sh, which runs on the PC itself.
set -euo pipefail
R=/w/root
say() { echo "$(date +%T) $*"; }

say "container tools (the container's own, from the internet)"
pacman-key --init >/dev/null 2>&1
pacman-key --populate archlinux >/dev/null 2>&1
pacman -Syu --noconfirm --needed --noprogressbar arch-install-scripts zstd >/dev/null

say "CachyOS key"
pacman -U --noconfirm --noprogressbar /pkgs/cachyos-keyring-*.pkg.tar.zst >/dev/null
pacman-key --populate cachyos >/dev/null 2>&1
pacman-key --list-keys 882DCFE48E2051D48E2562ABF3B607488DB35A47 >/dev/null

say "local repos from the download's databases"
REPOS=$(awk '/^\[/ && !/^\[options\]/ {gsub(/[][]/, ""); print}' /dlconf)
for r in $REPOS; do
  mkdir -p "/repo/$r"
  cp "/syncdb/$r.db" "/repo/$r/$r.db"
done
{
  printf '[options]\nArchitecture = x86_64 x86_64_v3\nCacheDir = /pkgs/\n'
  printf 'SigLevel = Required DatabaseOptional\nLocalFileSigLevel = Optional\n'
  # Each repo: the local database first; the real mirrors stay as a fallback for any
  # package missing from the cache (there should be none).
  awk '/^\[options\]/ {skip = 1; next}
       /^\[/ {skip = 0; print ""; print; print "Server = file:///repo/$repo"; next}
       !skip && /^Server/ {print}' /dlconf
} >/w/pacman.conf

say "install $(wc -w </w/packages.txt) names into $R"
mkdir -p "$R"
# shellcheck disable=SC2046
pacstrap -C /w/pacman.conf -c -M "$R" $(cat /w/packages.txt) >/w/out/pacstrap.log 2>&1 ||
  { tail -40 /w/out/pacstrap.log; exit 1; }
pacman --dbpath "$R/var/lib/pacman" -Q >/w/out/packages.txt
say "installed $(wc -l </w/out/packages.txt) packages"

say "configure"
# pacman: CachyOS's repo order for an x86-64-v3 machine, then Arch's.
[ -f "$R/etc/pacman.conf" ] && cp "$R/etc/pacman.conf" "$R/etc/pacman.conf.orig"
cat >"$R/etc/pacman.conf" <<'EOF'
[options]
HoldPkg = pacman glibc
Architecture = x86_64 x86_64_v3
Color
CheckSpace
VerbosePkgLists
ParallelDownloads = 5
SigLevel = Required DatabaseOptional
LocalFileSigLevel = Optional

[cachyos-v3]
Include = /etc/pacman.d/cachyos-v3-mirrorlist
[cachyos-core-v3]
Include = /etc/pacman.d/cachyos-v3-mirrorlist
[cachyos-extra-v3]
Include = /etc/pacman.d/cachyos-v3-mirrorlist
[cachyos]
Include = /etc/pacman.d/cachyos-mirrorlist
[core]
Include = /etc/pacman.d/mirrorlist
[extra]
Include = /etc/pacman.d/mirrorlist
[multilib]
Include = /etc/pacman.d/mirrorlist
EOF
{
  printf 'Server = https://geo.mirror.pkgbuild.com/$repo/os/$arch\n'
  printf 'Server = https://mirror.rackspace.com/archlinux/$repo/os/$arch\n'
  cat "$R/etc/pacman.d/mirrorlist"
} >/w/mirrorlist && mv /w/mirrorlist "$R/etc/pacman.d/mirrorlist"

# Language, keyboard, time: as on the PC's Windows (en-US, US keyboard, Paris).
sed -i 's/^#en_US.UTF-8 UTF-8/en_US.UTF-8 UTF-8/' "$R/etc/locale.gen"
arch-chroot "$R" locale-gen >/dev/null
echo LANG=en_US.UTF-8 >"$R/etc/locale.conf"
echo KEYMAP=us >"$R/etc/vconsole.conf"
ln -sf /usr/share/zoneinfo/Europe/Paris "$R/etc/localtime"
echo pc >"$R/etc/hostname"
printf '127.0.0.1 localhost\n::1 localhost\n127.0.1.1 pc.localdomain pc\n' >"$R/etc/hosts"

# initramfs: no autodetect (it would detect the homelab, not the PC), no kms (that
# would pull nouveau in ahead of the NVIDIA driver). night.sh runs mkinitcpio again
# on the PC itself.
mkdir -p "$R/etc/mkinitcpio.conf.d"
echo 'HOOKS=(base systemd modconf keyboard sd-vconsole block filesystems fsck)' >"$R/etc/mkinitcpio.conf.d/zz-pc.conf"
arch-chroot "$R" mkinitcpio -P >/w/out/mkinitcpio.log 2>&1 || { tail -20 /w/out/mkinitcpio.log; exit 1; }

# Services. scx: the loader picks lavd, in its auto mode (it follows the power profile,
# never raises it).
units=
for u in NetworkManager.service sshd.service systemd-timesyncd.service fstrim.timer \
  nix-daemon.socket ananicy-cpp.service scx_loader.service scx.service; do
  if [ -f "$R/usr/lib/systemd/system/$u" ]; then units="$units $u"; else say "no unit $u"; fi
done
[ -f "$R/usr/lib/systemd/system/scx_loader.service" ] &&
  printf 'default_sched = "scx_lavd"\ndefault_mode = "Auto"\n' >"$R/etc/scx_loader.toml"
# shellcheck disable=SC2086
systemctl --root="$R" enable $units
say "units on: $units"

# SSH: keys only. root takes the homelab's key and Claude's and the owner's, as the
# followers do; night.sh puts the pinned host key in.
mkdir -p "$R/etc/ssh/sshd_config.d" "$R/root/.ssh"
printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin prohibit-password\n' >"$R/etc/ssh/sshd_config.d/10-homelab.conf"
install -m 600 /w/authorized_keys "$R/root/.ssh/authorized_keys"
chmod 700 "$R/root/.ssh"

# sudo for wheel; root itself has no password (locked).
echo '%wheel ALL=(ALL:ALL) ALL' >"$R/etc/sudoers.d/10-wheel"
chmod 440 "$R/etc/sudoers.d/10-wheel"
arch-chroot "$R" passwd -l root >/dev/null

# Nix (pacman's package): flakes on, for home-manager.
mkdir -p "$R/etc/nix"
grep -q experimental-features "$R/etc/nix/nix.conf" 2>/dev/null ||
  printf 'experimental-features = nix-command flakes\ntrusted-users = root @wheel\n' >>"$R/etc/nix/nix.conf"

# Hyprland after login on tty1 (home-manager may take this over); tty2 stays a plain console.
cat >"$R/etc/profile.d/zz-hyprland.sh" <<'EOF'
if [ -z "${WAYLAND_DISPLAY:-}" ] && [ "${XDG_VTNR:-}" = 1 ] && [ "$(id -u)" -ne 0 ]; then
  if command -v start-hyprland >/dev/null 2>&1; then exec start-hyprland; else exec Hyprland; fi
fi
EOF

# night.sh writes a fresh machine id on the PC.
rm -f "$R/etc/machine-id"

say "pack"
cd "$R"
tar --numeric-owner --xattrs --xattrs-include='*' --acls -cpf - \
  --exclude='./proc/*' --exclude='./sys/*' --exclude='./dev/*' --exclude='./run/*' \
  --exclude='./tmp/*' --exclude='./var/cache/pacman/pkg/*' . |
  zstd -T0 -10 -q -o /w/out/system.tar.zst
zstd -tq /w/out/system.tar.zst
du -sh --apparent-size "$R" | awk '{print "raw " $1}'
say "packed: $(du -h /w/out/system.tar.zst | cut -f1)"
