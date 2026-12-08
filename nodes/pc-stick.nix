# The PC stick: NixOS's minimal live system with the tools to move a PC to a new OS
# (NTFS resize and read, btrfs, GPT, EFI boot entries, rsync, zstd). It does nothing by
# itself: it boots, takes the cable's DHCP address, and waits. The homelab finds it at
# the PC's address, checks its pinned host key, and drives every step over SSH (see
# nodes/pc/night.sh). So the install logic lives on the homelab, not on the stick.
{
  lib,
  pkgs,
  pcStick,
  ...
}: {
  isoImage.squashfsCompression = "zstd -Xcompression-level 6";
  isoImage.isoBaseName = lib.mkForce "pc-stick";
  boot.kernelParams = ["systemd.show_status=error"];
  boot.supportedFilesystems = ["ntfs" "btrfs" "vfat"];

  # SSH from the start; the homelab's key next to Claude's and the owner's (common.nix).
  systemd.services.sshd.wantedBy = lib.mkForce ["multi-user.target"];
  users.users.root.openssh.authorizedKeys.keys = lib.optional (pcStick.homelabKey != "") pcStick.homelabKey;
  # A fixed host key, so the homelab knows it talks to this stick and nothing else.
  environment.etc."ssh/pc_stick_host_ed25519_key" = lib.mkIf (pcStick.hostKey != "") {
    text = pcStick.hostKey;
    mode = "0600";
  };
  services.openssh.hostKeys = lib.mkForce [
    {
      path = "/etc/ssh/pc_stick_host_ed25519_key";
      type = "ed25519";
    }
  ];
  environment.etc."pc-stick-id".text = pcStick.id + "\n";

  environment.systemPackages = with pkgs; [
    btrfs-progs
    curl
    dosfstools
    e2fsprogs
    efibootmgr
    gptfdisk
    jq
    ntfs3g
    nvme-cli
    parted
    pv
    python3
    rsync
    smartmontools
    zstd
  ];

  services.getty.helpLine = lib.mkForce ''

    PC stick: the homelab drives this machine over SSH. Nothing happens here by itself.
    Follow it on the homelab page.
  '';
}
