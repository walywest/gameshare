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
    };
    host = {nixpkgs.hostPlatform = "x86_64-linux";};
    follower = nixpkgs.lib.nixosSystem {
      specialArgs = args;
      modules = [host disko.nixosModules.disko ./disk.nix ./common.nix ./follower.nix];
    };
    installer = nixpkgs.lib.nixosSystem {
      specialArgs = args;
      modules = [
        host
        "${nixpkgs}/nixos/modules/installer/cd-dvd/installation-cd-minimal.nix"
        ./common.nix
        ./installer.nix
      ];
    };
  in {
    packages.x86_64-linux = {
      installer = installer.config.system.build.isoImage;
      follower = follower.config.system.build.toplevel;
      follower-disko = follower.config.system.build.diskoScript;
      # The master's package cache (modules/nodes starts it), from the same nixpkgs.
      harmonia = nixpkgs.legacyPackages.x86_64-linux.harmonia;
    };
    nixosConfigurations = {inherit follower installer;};
  };
}
