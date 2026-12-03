# The stick joins the homelab's Wi-Fi by itself, for machines without a cable. The
# network comes from the nodes service (HOMELAB_WIFI_SSID, HOMELAB_WIFI_PSK), so it
# stays out of git; it does end up on the stick and in the master's store.
#
# The installer runs NetworkManager (installation-device.nix), so the stick gets a
# NetworkManager profile: a cable still works as before, and Wi-Fi joins when there's
# none. It also carries the follower's secrets file, which install.sh copies onto
# the follower's disk (see wifi-follower.nix), so the password never enters the
# follower's store or the package cache.
{
  lib,
  wifi,
  ...
}: let
  # NetworkManager keyfiles are GKeyFile: a backslash is an escape there.
  esc = lib.replaceStrings ["\\"] ["\\\\"];
in
  lib.mkIf (wifi.ssid != "") {
    environment.etc."NetworkManager/system-connections/homelab-wifi.nmconnection" = {
      mode = "0600"; # NetworkManager ignores a profile anyone else can read
      text = ''
        [connection]
        id=homelab-wifi
        type=wifi
        autoconnect=true

        [wifi]
        mode=infrastructure
        ssid=${esc wifi.ssid}

        [wifi-security]
        key-mgmt=wpa-psk
        psk=${esc wifi.psk}

        [ipv4]
        method=auto

        [ipv6]
        method=auto
      '';
    };
    # Read literally by wpa_supplicant on the follower (ext_password_backend=file).
    environment.etc."homelab-wifi.secrets" = {
      mode = "0600";
      text = "psk_homelab=${wifi.psk}\n";
    };
  }
