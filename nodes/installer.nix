# The USB stick: NixOS's minimal installer, plus homelab-install on tty1, which turns
# the machine into a follower by itself (see install.sh). The follower's packages
# aren't on the stick: they come from the master's store over the LAN.
{
  config,
  lib,
  pkgs,
  master,
  wifi,
  ...
}: let
  install = pkgs.writeShellApplication {
    name = "homelab-install";
    runtimeInputs = with pkgs; [
      coreutils
      curl
      findutils
      gawk
      gnugrep
      gnused
      iproute2
      jq
      util-linux
      config.nix.package
      config.system.build.nixos-install
      config.systemd.package
    ];
    text = builtins.readFile ./install.sh;
  };
in {
  isoImage.squashfsCompression = "zstd -Xcompression-level 6";
  # Boot messages would land in the middle of the installer's screen; errors still show.
  boot.kernelParams = ["systemd.show_status=error"];

  # SSH from the start (the installer only starts it by hand), so a failed install can
  # be looked at from the homelab.
  systemd.services.sshd.wantedBy = lib.mkForce ["multi-user.target"];

  # tty1 is the installer's; the other consoles keep their login prompt (Alt+F2).
  systemd.services."getty@tty1".enable = false;
  systemd.services."autovt@tty1".enable = false;

  systemd.services.homelab-install = {
    description = "Install this machine as a homelab follower";
    wantedBy = ["multi-user.target"];
    wants = ["network-online.target"];
    after = ["network-online.target" "systemd-user-sessions.service"];
    environment = {
      HOMELAB_MASTER = master;
      HOMELAB_WIFI = wifi.ssid;
    };
    serviceConfig = {
      ExecStart = lib.getExe install;
      StandardInput = "tty-force";
      StandardOutput = "tty";
      StandardError = "tty";
      TTYPath = "/dev/tty1";
      TTYReset = true;
      TTYVTDisallocate = true;
    };
  };
}
