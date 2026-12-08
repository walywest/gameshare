{
  description = "MyHomeLab followers: the USB stick that installs one, and the follower system";

  inputs = {
    # On the box, builds override this with the system's own nixpkgs (flake:nixpkgs),
    # so a follower is made of the packages the master already has in its store.
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.11";
    disko = {
      url = "github:nix-community/disko";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };

  outputs = {
    nixpkgs,
    disko,
    ...
  }: let
    # Per-build values come from the environment, so they stay out of git. The nodes
    # service (modules/nodes) sets them; reading them needs `nix build --impure`.
    env = name: default: let
      v = builtins.getEnv name;
    in
      if v == ""
      then default
      else v;
    args = {
      name = env "HOMELAB_NODE" "node0"; # the follower's hostname
      master = env "HOMELAB_MASTER" "192.168.1.11:8080"; # the homelab page's host:port
      cacheKey = env "HOMELAB_CACHE_KEY" ""; # public key of the master's package cache
      disk = env "HOMELAB_DISK" "/dev/sda"; # the disk the stick picked to erase
      keys = import ./keys.nix;
      # The Wi-Fi the stick and followers join when there's no cable (none if empty).
      # The password is only given to the stick's build (wifi-stick.nix).
      # The master's NixOS config, for its desktop on the follower (desktop.nix); none if empty.
      desktop = env "HOMELAB_DESKTOP" "";
      # "1": mission mode, the homelab here when the master is out of sight (mission.nix).
      mission = env "HOMELAB_MISSION" "";
      wifi = {
        ssid = env "HOMELAB_WIFI_SSID" "";
        psk = env "HOMELAB_WIFI_PSK" "";
      };
    };
    host = {nixpkgs.hostPlatform = "x86_64-linux";};
    follower = nixpkgs.lib.nixosSystem {
      specialArgs = args;
      modules = [host disko.nixosModules.disko ./disk.nix ./common.nix ./follower.nix ./wifi-follower.nix ./desktop.nix ./mission.nix];
    };
    installer = nixpkgs.lib.nixosSystem {
      specialArgs = args;
      modules = [
        host
        "${nixpkgs}/nixos/modules/installer/cd-dvd/installation-cd-minimal.nix"
        ./common.nix
        ./installer.nix
        ./wifi-stick.nix
      ];
    };
    # The stick that moves a PC to a new OS (pc-stick.nix); the homelab drives it.
    pcStick = nixpkgs.lib.nixosSystem {
      specialArgs =
        args
        // {
          pcStick = {
            id = env "HOMELAB_PC_ID" "pc-stick";
            homelabKey = env "HOMELAB_PC_HOMELAB_KEY" "";
            hostKey = let f = env "HOMELAB_PC_HOSTKEY_FILE" ""; in if f == "" then "" else builtins.readFile f;
          };
        };
      modules = [
        host
        "${nixpkgs}/nixos/modules/installer/cd-dvd/installation-cd-minimal.nix"
        ./common.nix
        ./pc-stick.nix
      ];
    };
  in {
    packages.x86_64-linux = {
      pc-stick = pcStick.config.system.build.isoImage;
      installer = installer.config.system.build.isoImage;
      follower = follower.config.system.build.toplevel;
      follower-disko = follower.config.system.build.diskoScript;
      # The master's package cache (modules/nodes starts it), from the same nixpkgs.
      harmonia = nixpkgs.legacyPackages.x86_64-linux.harmonia;
    };
    nixosConfigurations = {inherit follower installer;};
  };
}
