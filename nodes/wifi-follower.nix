# A follower without a cable stays on the homelab's Wi-Fi. Only the network's name
# is in its system; the password is in /etc/homelab-wifi.secrets, which the stick
# wrote onto its disk (wifi-stick.nix, install.sh). So the follower's store, and the
# master's package cache that serves it, never hold the password.
#
# On a machine with no Wi-Fi card, wpa_supplicant just waits for one: nothing fails.
{
  lib,
  pkgs,
  wifi,
  ...
}:
lib.mkIf (wifi.ssid != "") {
  networking.wireless = {
    enable = true;
    secretsFile = "/etc/homelab-wifi.secrets";
    networks.${wifi.ssid}.pskRaw = "ext:psk_homelab";
  };
  # wpa_supplicant runs as its own user and reads the file itself.
  systemd.tmpfiles.rules = ["z /etc/homelab-wifi.secrets 0600 wpa_supplicant wpa_supplicant -"];
  # A server on Wi-Fi: power saving makes it slow to answer, or drop off.
  services.udev.extraRules = ''
    ACTION=="add", SUBSYSTEM=="net", KERNEL=="wl*", RUN+="${pkgs.iw}/bin/iw dev $name set power_save off"
  '';
}
