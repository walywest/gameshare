# A follower: a machine that lends its disk to the homelab. It runs nothing else, so
# its system stays small (no desktop), and it keeps running on its own: the master
# rebooting doesn't touch it.
{
  lib,
  pkgs,
  modulesPath,
  name,
  master,
  ...
}: let
  masterHost = lib.head (lib.splitString ":" master);
  hello = pkgs.writeShellApplication {
    name = "homelab-hello";
    runtimeInputs = with pkgs; [coreutils curl iproute2 jq];
    text = ''
      route=$(ip -j route get ${masterHost})
      dev=$(jq -r '.[0].dev' <<<"$route")
      read -r size free < <(df -B1 --output=size,avail /srv/share | tail -1)
      jq -cn --arg mac "$(cat "/sys/class/net/$dev/address")" --arg ip "$(jq -r '.[0].prefsrc' <<<"$route")" \
        --arg name ${name} --arg system "$(readlink /run/current-system)" \
        --argjson size "$size" --argjson free "$free" --argjson uptime "$(cut -d. -f1 /proc/uptime)" \
        '{stage: "follower", $mac, $ip, $name, $system, data: {$size, $free}, $uptime}' |
        curl -fsS -m 15 -H 'Content-Type: application/json' --data-binary @- \
          http://${master}/svc/nodes/api/hello >/dev/null
    '';
  };
in {
  # The hardware is unknown when this is built (before the machine said hello), so the
  # kernel gets the drivers for any of it.
  imports = [(modulesPath + "/profiles/all-hardware.nix") ./power.nix];
  hardware.enableRedistributableFirmware = true;

  networking.hostName = name;

  # GRUB for both: EFI (installed as the removable default, so no NVRAM entry is
  # needed) and BIOS (disko points it at the disk, through the EF02 partition).
  boot.loader.grub = {
    enable = true;
    efiSupport = true;
    efiInstallAsRemovable = true;
  };

  # The data disk, for the master only. Files written through it belong to the
  # master's homelab user (uid 1000, group users), whoever writes them. NFSv4 only:
  # one port.
  services.nfs.server = {
    enable = true;
    exports = ''
      /srv/share ${masterHost}(rw,sync,no_subtree_check,all_squash,anonuid=1000,anongid=100)
    '';
  };
  services.nfs.settings.nfsd = {
    vers3 = false;
    "vers4.0" = false;
  };
  networking.firewall.allowedTCPPorts = [2049];
  systemd.tmpfiles.rules = ["d /srv/share 0775 1000 100 -"];

  # A laptop with its lid shut keeps serving; nothing ever sleeps.
  services.logind.settings.Login = {
    HandleLidSwitch = "ignore";
    HandleLidSwitchExternalPower = "ignore";
    HandleLidSwitchDocked = "ignore";
    HandleSuspendKey = "ignore";
    HandleHibernateKey = "ignore";
    IdleAction = "ignore";
  };
  systemd.targets = lib.genAttrs ["sleep" "suspend" "hibernate" "hybrid-sleep"] (_: {enable = false;});

  # Keep the store small (the master's grew to 47 GB keeping every generation):
  # weekly, drop generations older than a week, and hard-link identical files.
  nix.gc = {
    automatic = true;
    dates = "weekly";
    options = "--delete-older-than 7d";
    persistent = true;
  };
  nix.optimise.automatic = true;
  documentation.enable = false;

  # Tell the master it's here, every minute: address, data disk, uptime.
  systemd.services.homelab-hello = {
    description = "Report to the homelab master";
    wants = ["network-online.target"];
    after = ["network-online.target"];
    serviceConfig = {
      Type = "oneshot";
      ExecStart = lib.getExe hello;
    };
  };
  systemd.timers.homelab-hello = {
    wantedBy = ["timers.target"];
    timerConfig = {
      OnBootSec = "15s";
      OnUnitActiveSec = "60s";
    };
  };

  environment.systemPackages = with pkgs; [htop pciutils smartmontools usbutils];

  system.stateVersion = "26.11";
}
