# Energy saving that keeps the machine reachable (master and followers alike):
# nodes/power/powerd.py turns the backlight off after a minute without input or
# with the lid shut, and runs power-profiles-daemon's power-saver whenever nobody
# needs the machine (no input, CPU or network activity for 3 minutes).
# Nothing sleeps: the lid only ever darkens the screen.
# The master's NixOS config (~/Desktop/nix-config, modules/homelab-power.nix) has a
# copy of this file and of powerd.py: keep them the same.
{pkgs, ...}: {
  services.power-profiles-daemon.enable = true;

  services.logind.settings.Login = {
    HandleLidSwitch = "ignore";
    HandleLidSwitchDocked = "ignore";
    HandleLidSwitchExternalPower = "ignore";
  };

  systemd.services.homelab-power = {
    description = "Screen off when idle, power-saver when nobody needs the machine";
    wantedBy = ["multi-user.target"];
    after = ["power-profiles-daemon.service"];
    path = [pkgs.power-profiles-daemon];
    serviceConfig = {
      ExecStart = "${pkgs.python3}/bin/python3 -I ${./power/powerd.py}";
      Restart = "always";
      RestartSec = 10;
    };
  };
}
