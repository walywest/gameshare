# A follower without a cable stays on the homelab's Wi-Fi. Only the network's name
# is in its system; the password is in /etc/homelab-wifi.secrets, which the stick
# wrote onto its disk (wifi-stick.nix, install.sh). So the follower's store, and the
# master's package cache that serves it, never hold the password.
#
# A headless follower runs wpa_supplicant with just that network. One with the
# master's desktop (desktop.nix) is also someone's laptop: it runs NetworkManager,
# as the master does, so other networks can be joined from the tray (nm-applet) or
# Super+N; the homelab's network is a profile filled in from the same file.
#
# On a machine with no Wi-Fi card, both just wait for one: nothing fails.
{
  lib,
  pkgs,
  wifi,
  desktop,
  ...
}:
lib.mkIf (wifi.ssid != "") (lib.mkMerge [
  (lib.mkIf (desktop == "") {
    networking.wireless = {
      enable = true;
      secretsFile = "/etc/homelab-wifi.secrets";
      networks.${wifi.ssid}.pskRaw = "ext:psk_homelab";
    };
    # wpa_supplicant runs as its own user and reads the file itself.
    systemd.tmpfiles.rules = ["z /etc/homelab-wifi.secrets 0600 wpa_supplicant wpa_supplicant -"];
  })
  (lib.mkIf (desktop != "") {
    networking.networkmanager.enable = true;
    # The homelab's network as a NetworkManager profile, written at boot from the
    # secrets file (as root): the password is never in the store. Rewritten on each
    # boot, so it follows the file.
    systemd.services.homelab-wifi-profile = {
      description = "The homelab's Wi-Fi as a NetworkManager profile";
      wantedBy = ["NetworkManager.service"];
      before = ["NetworkManager.service"];
      unitConfig.ConditionPathExists = "/etc/homelab-wifi.secrets";
      serviceConfig.Type = "oneshot";
      script = ''
        psk=$(sed -n 's/^psk_homelab=//p' /etc/homelab-wifi.secrets)
        esc() { printf '%s' "$1" | sed 's/\\/\\\\/g'; } # GKeyFile: a backslash is an escape
        umask 077
        mkdir -p /etc/NetworkManager/system-connections
        cat > /etc/NetworkManager/system-connections/homelab-wifi.nmconnection <<EOF
        [connection]
        id=homelab-wifi
        type=wifi
        autoconnect=true

        [wifi]
        mode=infrastructure
        ssid=$(esc ${lib.escapeShellArg wifi.ssid})

        [wifi-security]
        key-mgmt=wpa-psk
        psk=$(esc "$psk")

        [ipv4]
        method=auto

        [ipv6]
        method=auto
        EOF
      '';
    };
    systemd.tmpfiles.rules = ["z /etc/homelab-wifi.secrets 0600 root root -"];
  })
  {
    # A server on Wi-Fi: power saving makes it slow to answer, or drop off.
    services.udev.extraRules = ''
      ACTION=="add", SUBSYSTEM=="net", KERNEL=="wl*", RUN+="${pkgs.iw}/bin/iw dev $name set power_save off"
    '';
  }
])
