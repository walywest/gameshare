# Windows games on a follower with a desktop (desktop.nix), through Wine.
#
# The Wine is the master's own: the Wine-GE build its Lutris has (a Proton-based
# Wine), copied to <games>/wine. Prebuilt for ordinary Linux, it runs here through
# nix-ld, with the libraries it loads listed below (all already in the master's
# store, so nothing is downloaded). Games and their prefixes live on the data disk:
#
#   /srv/share/<user>/Games/<Game>/              the installed game
#   /srv/share/<user>/Games/wine/<build>/        the Wine
#   /srv/share/<user>/Games/prefixes/<game>/     one Wine prefix per game
#   /srv/share/<user>/Games/saves/<folder>/      the game's saves, linked into the prefix
#
# `zomboid` (and "Project Zomboid" in the app finder, Alt+Space) starts Project
# Zomboid; the first start makes its prefix.
{
  lib,
  pkgs,
  desktop,
  ...
}: let
  user = "dumbledoor";
  games = "/srv/share/${user}/Games";
  wine = "${games}/wine/wine-ge-8-26-x86_64";

  # play <prefix name> <game folder> <exe> <saves folder>: Wine with this machine's
  # libraries and GPU, a 64-bit prefix made on first use, the saves linked in.
  play = pkgs.writeShellApplication {
    name = "homelab-play";
    runtimeInputs = with pkgs; [coreutils];
    text = ''
      name=$1 dir=$2 exe=$3 saves=$4
      shift 4
      w=${wine}
      [ -x "$w/bin/wine64" ] || { echo "no Wine at $w" >&2; exit 1; }
      export WINEPREFIX=${games}/prefixes/$name WINEARCH=win64 WINEDEBUG=''${WINEDEBUG:--all}
      export WINELOADER=$w/bin/wine64 WINESERVER=$w/bin/wineserver WINEDLLPATH=$w/lib64/wine
      # no Windows menu entries or file associations, no Mono/Gecko prompts
      export WINEDLLOVERRIDES="winemenubuilder.exe=d;mscoree=d;mshtml=d"
      # Wine's own libraries first, then the GPU's, then the system's (nix-ld)
      export NIX_LD_LIBRARY_PATH=$w/lib64:/run/opengl-driver/lib:/run/current-system/sw/share/nix-ld/lib
      if [ ! -e "$WINEPREFIX/system.reg" ]; then
        mkdir -p "$WINEPREFIX"
        "$w/bin/wine64" wineboot -i
        "$w/bin/wineserver" -w
      fi
      if [ -n "$saves" ]; then
        home=$WINEPREFIX/drive_c/users/$USER
        mkdir -p "$home" "${games}/saves/$saves"
        if [ ! -L "$home/$saves" ]; then
          [ -d "$home/$saves" ] && cp -an "$home/$saves/." "${games}/saves/$saves/" && rm -rf "''${home:?}/$saves"
          ln -s "${games}/saves/$saves" "$home/$saves"
        fi
      fi
      cd "${games}/$dir"
      exec "$w/bin/wine64" "$exe" "$@"
    '';
  };

  # Project Zomboid (Build 42, its own Java 25 inside). Two things it needs here:
  # - -nosteam: this copy's Steam layer (OnlineFix) wants a running Steam client,
  #   and stops with "SteamAPI_Init() failed" without one. Single player and LAN
  #   games work without Steam.
  # - Java 25's net.dll delay-loads iphlpapi.GetAnycastIpAddressTable, which this
  #   Wine (8.x) doesn't have: Java dies with 0xc06d007f at its first look at the
  #   network adapters. The name is patched to GetUnicastIpAddressTable (same
  #   signature, same length); the original stays as net.dll.orig.
  zomboid = pkgs.writeShellApplication {
    name = "zomboid";
    runtimeInputs = with pkgs; [coreutils gnugrep gnused];
    text = ''
      net="${games}/Project Zomboid/jre64/bin/net.dll"
      if [ -f "$net" ] && LC_ALL=C grep -qa GetAnycastIpAddressTable "$net"; then
        cp -n "$net" "$net.orig"
        LC_ALL=C sed -i 's/GetAnycastIpAddressTable/GetUnicastIpAddressTable/g' "$net"
      fi
      exec ${lib.getExe play} zomboid "Project Zomboid" ProjectZomboid64.exe Zomboid -nosteam "$@"
    '';
  };
  zomboidDesktop = pkgs.makeDesktopItem {
    name = "project-zomboid";
    desktopName = "Project Zomboid";
    exec = "zomboid";
    icon = "${games}/Project Zomboid/launcher/logoProjectZomboid.png";
    categories = ["Game"];
  };
in
  lib.mkIf (desktop != "") {
    environment.systemPackages = [zomboid zomboidDesktop];
    programs.nix-ld.enable = true;
    # What Wine-GE loads (readelf and its unix .so files), all in the master's store.
    programs.nix-ld.libraries = with pkgs; [
      stdenv.cc.cc.lib
      zlib
      glib
      dbus
      systemd # libudev
      alsa-lib
      libpulseaudio
      fontconfig
      freetype
      gnutls
      libgcrypt
      gmp
      krb5
      libunwind
      libusb1
      libdrm
      libglvnd # libGL, through Mesa in /run/opengl-driver
      vulkan-loader
      xorg.libX11
      xorg.libXext
      xorg.libXi
      xorg.libXrandr
      xorg.libXrender
      xorg.libXcursor
      xorg.libXinerama
      xorg.libXcomposite
      xorg.libXfixes
      xorg.libXxf86vm
    ];
    hardware.graphics.enable = true;
  }
