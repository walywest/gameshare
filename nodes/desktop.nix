# The master's desktop on a follower, for someone sitting at it.
#
# HOMELAB_DESKTOP is the master's NixOS config (the owner's nix-config); empty means
# no desktop. Its config/{hypr,foot,waybar} and the wallpaper hyprpaper.conf names
# are read at build time, and the packages are the ones the master's config uses,
# from the same nixpkgs (NODES_NIXPKGS=flake:nixpkgs). So a follower's desktop is
# the master's, made of store paths the master already has: nothing is downloaded,
# and rebuilding the follower brings it back in line with the master.
#
# Only one thing differs: the browser key (Alt+G) opens Firefox, the master's
# Firefox Flatpak copied over the LAN, since Chrome isn't on followers.
#
# The login is dumbledoor (uid 1000, the owner of the share's files, as on the
# master): log in on tty1 and Hyprland starts, as on the master. Its password is
# set by hand (users are mutable), never in the store.
#
# The follower's job doesn't change: sleep stays masked, the lid is ignored, and
# the Wi-Fi joins the homelab's network by itself (wifi-follower.nix: NetworkManager,
# as on the master, so it can join others too).
{
  lib,
  pkgs,
  desktop,
  ...
}: let
  user = "dumbledoor";
  home = "/home/${user}";
  conf = /. + desktop + "/config";
  src = name:
    builtins.path {
      path = conf + "/${name}";
      name = "master-${name}";
    };
  hypr = pkgs.runCommandLocal "master-hypr" {} ''
    cp -r ${src "hypr"} $out
    chmod -R u+w $out
    substituteInPlace $out/hyprland.lua \
      --replace-fail '"flatpak run com.google.Chrome"' '"flatpak run org.mozilla.firefox"'
  '';
  # "wallpaper = ~/walls/..." in hyprpaper.conf: the same picture, at the same place.
  paper = let
    line = lib.findFirst (lib.hasPrefix "wallpaper") "" (lib.splitString "\n" (builtins.readFile (conf + "/hypr/hyprpaper.conf")));
    rel = lib.removePrefix "~/" (lib.trim (lib.last (lib.splitString "=" line)));
  in
    if rel != "" && builtins.pathExists (/. + "${home}/${rel}")
    then {
      inherit rel;
      file = builtins.path {
        path = /. + "${home}/${rel}";
        name = "master-wallpaper";
      };
    }
    else null;
  # The master's home/services.nix: the Super+N Wi-Fi picker draws with rofi.
  dmenuConf = pkgs.writeText "networkmanager-dmenu.ini" ''
    [dmenu]
    dmenu_command = rofi
    rofi_highlight = True
    compact = True
  '';
in
  lib.mkIf (desktop != "") {
    # ~/Downloads is a folder on the data disk (/srv/share), mounted in place so
    # sandboxed apps (the Firefox Flatpak) see it as a plain folder.
    fileSystems."${home}/Downloads" = {
      device = "/srv/share/${user}/Downloads";
      fsType = "none";
      options = ["bind" "nofail" "x-systemd.requires-mounts-for=/srv/share"];
    };
    users.users.${user} = {
      isNormalUser = true;
      uid = 1000;
      extraGroups = ["wheel" "video" "audio" "input" "networkmanager"];
    };
    # As on the master: a getty login on tty1 starts Hyprland.
    programs.bash.loginShellInit = ''
      if [ "$USER" = ${user} ] && [ "$(tty)" = /dev/tty1 ] && [ -z "''${WAYLAND_DISPLAY:-}" ]; then
        exec Hyprland
      fi
    '';
    systemd.tmpfiles.rules =
      [
        "d ${home}/.config 0755 ${user} users -"
        "L+ ${home}/.config/hypr - - - - ${hypr}"
        "L+ ${home}/.config/foot - - - - ${src "foot"}"
        "L+ ${home}/.config/waybar - - - - ${src "waybar"}"
        "d ${home}/.config/networkmanager-dmenu 0755 ${user} users -"
        "L+ ${home}/.config/networkmanager-dmenu/config.ini - - - - ${dmenuConf}"
        # Downloads live on the data disk: the system partition is small.
        "d /srv/share/${user} 0755 ${user} users -"
        "d /srv/share/${user}/Downloads 0755 ${user} users -"
        "d ${home}/Downloads 0755 ${user} users -"
      ]
      ++ lib.optionals (paper != null) [
        "d ${home}/${dirOf paper.rel} 0755 ${user} users -"
        "L+ ${home}/${paper.rel} - - - - ${paper.file}"
      ];

    # The master's configuration.nix, modules/common.nix and personal.nix (desktop parts).
    programs.hyprland = {
      enable = true;
      xwayland.enable = true;
    };
    environment.systemPackages = with pkgs; [
      foot
      kitty
      waybar
      hyprpaper
      wofi
      rofi
      dunst
      libnotify
      kdePackages.dolphin
      hyprland-qt-support
      hyprpolkitagent
      wl-clipboard
      networkmanagerapplet # nm-applet (started by hyprland.lua)
      networkmanager_dmenu # Super+N
      gnome-themes-extra
      adwaita-icon-theme
      adwaita-qt
    ];
    fonts.packages = with pkgs; [
      fira-code
      jetbrains-mono
      nerd-fonts.fira-code
      nerd-fonts.jetbrains-mono
      nerd-fonts.symbols-only
    ];
    fonts.fontconfig.defaultFonts.monospace = ["FiraCode Nerd Font" "JetBrainsMono Nerd Font"];
    services.dbus.packages = [pkgs.dunst]; # notify-send starts it
    systemd.user.services.hyprpolkitagent = {
      description = "Hyprland Polkit authentication agent";
      wantedBy = ["graphical-session.target"];
      after = ["graphical-session.target"];
      serviceConfig = {
        ExecStart = "${pkgs.hyprpolkitagent}/libexec/hyprpolkitagent";
        Restart = "on-failure";
      };
    };
    security.polkit.enable = true;
    services.udisks2.enable = true;
    services.gvfs.enable = true;
    hardware.bluetooth.enable = true;
    services.blueman.enable = true;
    services.pulseaudio.enable = false;
    security.rtkit.enable = true;
    services.pipewire = {
      enable = true;
      alsa.enable = true;
      alsa.support32Bit = true;
      pulse.enable = true;
      jack.enable = true;
    };
    # The master's home/xdg.nix and theming.nix.
    xdg.portal = {
      enable = true;
      extraPortals = [pkgs.xdg-desktop-portal-gtk];
      config = {
        common.default = ["gtk"];
        hyprland.default = ["hyprland" "gtk"];
      };
    };
    environment.etc."xdg/gtk-3.0/settings.ini".text = ''
      [Settings]
      gtk-theme-name=Adwaita-dark
      gtk-icon-theme-name=Adwaita
      gtk-application-prefer-dark-theme=1
    '';
    environment.sessionVariables = {
      QT_QPA_PLATFORMTHEME = "gtk3";
      QT_STYLE_OVERRIDE = "adwaita-dark";
      NIXOS_OZONE_WL = "1";
    };
    # Firefox: the master's Flatpak, copied over the LAN (never from Flathub).
    services.flatpak.enable = true;
  }
