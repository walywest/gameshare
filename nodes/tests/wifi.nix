# Wi-Fi rehearsal for the follower stick, with simulated radios (mac80211_hwsim).
# In each VM: phy0 is an access point in its own network namespace (hostapd + DHCP),
# phy1 is the machine's Wi-Fi card, set up by the repo's own modules
# (wifi-stick.nix, wifi-follower.nix). From the repo root, about 4 minutes:
#   nix build --impure -L -f nodes/tests/wifi.nix follower stick
let
  nodes = toString ./..;
  flake = builtins.getFlake "path:${nodes}";
  nixpkgs = flake.inputs.nixpkgs;
  pkgs = nixpkgs.legacyPackages.x86_64-linux;
  wifi = {
    ssid = "Test Net";
    psk = "T3st$pass@word!x\\y";
  };

  ap = {
    pkgs,
    lib,
    ...
  }: {
    # Test VMs turn Wi-Fi off (mkVMOverride false, priority 10); real machines don't.
    networking.wireless.enable = lib.mkOverride 5 true;
    boot.kernelModules = ["mac80211_hwsim"];
    boot.extraModprobeConfig = "options mac80211_hwsim radios=2";
    environment.systemPackages = [pkgs.iw pkgs.wpa_supplicant];
    environment.etc."test-ap.conf".text = ''
      interface=wlan0
      driver=nl80211
      ssid=${wifi.ssid}
      hw_mode=g
      channel=1
      wpa=2
      wpa_key_mgmt=WPA-PSK
      rsn_pairwise=CCMP
      wpa_passphrase=${wifi.psk}
    '';
    # The AP's radio goes into its own namespace before anything grabs it, so the
    # machine sees only its own card (wlan1), as on real hardware.
    systemd.services.test-ap = {
      wantedBy = ["multi-user.target"];
      before = ["wpa_supplicant.service" "NetworkManager.service"];
      after = ["systemd-modules-load.service"];
      path = with pkgs; [iw iproute2 hostapd dnsmasq coreutils];
      serviceConfig.Type = "simple";
      script = ''
        until [ -e /sys/class/ieee80211/phy0 ] && [ -e /sys/class/net/wlan0 ]; do sleep 0.2; done
        ip netns add ap
        iw phy phy0 set netns name ap
        ip netns exec ap ip link set lo up
        ip netns exec ap ip addr add 10.9.0.1/24 dev wlan0
        ip netns exec ap dnsmasq --interface=wlan0 --bind-interfaces --dhcp-range=10.9.0.10,10.9.0.50,1h \
          --conf-file=/dev/null --pid-file=/run/test-dnsmasq.pid --dhcp-leasefile=/run/test-dnsmasq.leases
        exec ip netns exec ap hostapd /etc/test-ap.conf
      '';
    };
  };
in {
  follower = pkgs.testers.runNixOSTest {
    name = "homelab-follower-wifi";
    nodes.machine = {...}: {
      imports = [ap "${nodes}/wifi-follower.nix"];
      _module.args.wifi = {inherit (wifi) ssid; psk = "";}; # the follower never gets the password
      # What install.sh leaves on the follower's disk: root's, 0600.
      environment.etc."homelab-wifi.secrets" = {
        mode = "0600";
        text = "psk_homelab=${wifi.psk}\n";
      };
    };
    testScript = ''
      machine.wait_for_unit("test-ap.service")
      machine.wait_for_unit("wpa_supplicant.service")
      machine.wait_until_succeeds("journalctl -u wpa_supplicant -o cat | grep -q 'CTRL-EVENT-CONNECTED'", timeout=90)
      machine.succeed("iw dev wlan1 link | grep -qxF $'\\tSSID: Test Net'")
      machine.wait_until_succeeds("ip -4 addr show wlan1 | grep -q 'inet 10.9.0.'", timeout=60)
      machine.succeed("ping -c 2 -W 2 10.9.0.1")
      print(machine.succeed("stat -c '%U %a' /etc/homelab-wifi.secrets"))
      machine.succeed("[ \"$(stat -c '%U %a' /etc/homelab-wifi.secrets)\" = 'wpa_supplicant 600' ]")
      print(machine.succeed("iw dev wlan1 link; journalctl -u wpa_supplicant -o cat | grep -E 'Key negotiation|CONNECTED'"))
    '';
  };

  stick = pkgs.testers.runNixOSTest {
    name = "homelab-stick-wifi";
    node.pkgsReadOnly = false; # the installer profile sets nixpkgs.overlays
    nodes.machine = {modulesPath, ...}: {
      imports = [ap "${modulesPath}/profiles/installation-device.nix" "${nodes}/wifi-stick.nix"];
      _module.args.wifi = wifi;
    };
    testScript = ''
      machine.wait_for_unit("test-ap.service")
      machine.wait_for_unit("NetworkManager.service")
      machine.wait_until_succeeds("nmcli -t -f NAME,DEVICE con show --active | grep -q '^homelab-wifi:wlan1$'", timeout=90)
      machine.wait_until_succeeds("ip -4 addr show wlan1 | grep -q 'inet 10.9.0.'", timeout=60)
      machine.succeed("ping -c 2 -W 2 10.9.0.1")
      print(machine.succeed("nmcli -t -f NAME,TYPE,DEVICE con show --active"))
      # what install.sh copies onto the follower
      machine.succeed("[ \"$(stat -c '%U %a' /etc/homelab-wifi.secrets)\" = 'root 600' ]")
      machine.succeed("grep -qxF 'psk_homelab=${wifi.psk}' /etc/homelab-wifi.secrets")
    '';
  };
}
