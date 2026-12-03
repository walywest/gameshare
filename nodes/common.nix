# Shared by the stick and the follower: SSH with keys only, and the master's package
# cache, so both get what they need from the homelab rather than the internet.
{
  lib,
  master,
  cacheKey,
  keys,
  ...
}: {
  services.openssh = {
    enable = true;
    settings = {
      PasswordAuthentication = false;
      KbdInteractiveAuthentication = false;
      PermitRootLogin = "prohibit-password";
    };
  };
  users.users.root.openssh.authorizedKeys.keys = keys;

  nix.settings = {
    experimental-features = ["nix-command" "flakes"];
    # The master's store, limited to what followers are made of (modules/nodes).
    extra-substituters = ["http://${master}/svc/nodes/cache"];
    extra-trusted-public-keys = lib.optional (cacheKey != "") cacheKey;
  };

  time.timeZone = "Africa/Casablanca"; # the master's
}
