# Mission mode: a follower that leaves home takes the homelab with it.
#
# Like a shuttle off a carrier: while the follower can see the master it is just
# a follower. When it can't (another network for a minute, or the master silent
# for ten minutes at home, longer than its 05:00 upgrade reboot), it starts its
# own copy of the homelab: the page on http://localhost:8080 and FitFast, sharing
# the follower's data disk (/srv/share). Back in sight of the master, it stops,
# but only once FitFast has nothing downloading; the files stay on its disk.
#
# The copy is a bundle the master packs (nodes/mission/pack.sh): its Go server,
# FitFast at the master's commit, FitFast's Python environment and browser, and
# the environment FitFast runs with there. `mission install <bundle>` brings it
# over from the master's cache only, onto the data disk. Nothing comes from the
# internet, and the follower runs exactly what the master runs.
#
# Downloads from the homelab page: the page can send a download to this follower
# ("Download on"). The watcher (mission/watch.sh) checks in with the master every
# 30 s, hands what's waiting to the local FitFast and reports its queue, so the
# page shows it. The homelab here then runs at home too, until nothing is left to
# download; one that's still going when the follower leaves just carries on.
#
#   mission status | start | stop | install <bundle store path>
#
# start runs it now and keeps it running until stop; stop also pauses the
# automatic start until new work comes from the page or the follower moves
# between home and away.
{
  lib,
  pkgs,
  master,
  name,
  wifi,
  mission,
  ...
}: let
  user = "dumbledoor";
  dir = "/srv/share/.mission";
  state = "/var/lib/homelab-mission";
  cache = "http://${master}/svc/nodes/cache";

  run = pkgs.writeShellScript "homelab-mission-run" ''
    set -eu
    d=${dir}/current
    . "$d/env"
    export GAMESHARE_REPO="$d/repo" HOME=/home/${user}
    exec "$d/bin/game-share" 8080 /srv/share
  '';

  watch = pkgs.writeShellApplication {
    name = "homelab-mission-watch";
    runtimeInputs = with pkgs; [coreutils curl gnugrep gnused jq networkmanager systemd util-linux];
    text = ''
      MASTER=${lib.escapeShellArg master} NAME=${lib.escapeShellArg name}
      HOME_SSID=${lib.escapeShellArg wifi.ssid} DIR=${dir} STATE=${state}
      ${builtins.readFile ./mission/watch.sh}
    '';
  };

  cli = pkgs.writeShellApplication {
    name = "mission";
    runtimeInputs = with pkgs; [coreutils curl gnugrep gnused gnutar jq networkmanager systemd nix findutils];
    text = ''
      cmd=''${1:-status}
      state=${state}
      say() { echo "mission: $*"; logger -t homelab-mission "$*" 2>/dev/null || true; }
      atHome() { curl -fsS -m 4 http://${master}/api/version 2>/dev/null | grep -q '"commit"'; }
      [ "$(id -u)" = 0 ] || [ "$cmd" = status ] || { echo "mission $cmd: run it as root (sudo)" >&2; exit 1; }
      mkdir -p "$state" 2>/dev/null || true
      case $cmd in
        status)
          echo "mission: $(systemctl is-active homelab-mission.service)$( [ -e "$state/manual" ] && echo ', started by hand')$( [ -e "$state/paused" ] && echo ', automatic start paused')"
          echo "bundle:  $(cat ${dir}/current/commit 2>/dev/null || echo none) ($(readlink ${dir}/current 2>/dev/null || echo -))"
          if atHome; then echo "master:  in sight (${master})"; else echo "master:  out of sight for $(cat "$state/fails" 2>/dev/null || echo 0) checks"; fi
          [ -s "$state/downloads.json" ] && jq -r '"here:    \(.games | length) downloads, \([.games[] | select(.state | IN("queued", "scraping", "downloading", "extracting", "paused"))] | length) unfinished"' "$state/downloads.json" 2>/dev/null || true
          ;;
        start)
          [ -e ${dir}/current/env ] || { echo "no bundle installed: mission install <bundle>" >&2; exit 1; }
          touch "$state/manual"; rm -f "$state/paused"
          systemctl start homelab-mission.service && say "started by hand: http://localhost:8080"
          ;;
        stop)
          rm -f "$state/manual"; touch "$state/paused"
          systemctl stop homelab-mission.service && say "stopped by hand"
          ;;
        watch) # every 30 s, from homelab-mission-watch.timer
          exec ${lib.getExe watch}
          ;;
        install)
          b=''${2:?mission install <bundle store path>}
          systemctl -q is-active homelab-mission.service && { echo "stop the mission first" >&2; exit 1; }
          rm -rf /root/.cache/nix   # forget earlier "not in this cache" answers
          say "copying $b from the master's cache"
          nix --extra-experimental-features nix-command copy --from ${cache} "$b"
          mapfile -t deps < <(tar -xOf "$b" ./paths.txt)
          nix --extra-experimental-features nix-command copy --from ${cache} "''${deps[@]}"
          rm -rf /nix/var/nix/gcroots/homelab-mission; mkdir -p /nix/var/nix/gcroots/homelab-mission
          i=0; for p in "''${deps[@]}"; do ln -s "$p" "/nix/var/nix/gcroots/homelab-mission/$i"; i=$((i + 1)); done
          id=$(basename "$b" | cut -c1-12)
          d=${dir}/$id
          rm -rf "$d"; mkdir -p "$d"
          tar -xf "$b" -C "$d"
          sed -i "s|@VENV@|$d/venv|g" "$d/env"
          chown -R ${user}:users ${dir}
          # FitFast's browser lives with the bundle, on the data disk.
          home=/home/${user}; mkdir -p "$home/.cache"; chown ${user}:users "$home/.cache"
          if [ -d "$home/.cache/camoufox" ] && [ ! -L "$home/.cache/camoufox" ]; then rm -rf "$home/.cache/camoufox"; fi
          ln -sfn "$d/camoufox" "$home/.cache/camoufox"; chown -h ${user}:users "$home/.cache/camoufox"
          ln -sfn "$d" ${dir}/current
          find ${dir} -mindepth 1 -maxdepth 1 -type d ! -name "$id" -exec rm -rf {} +
          nix-store --delete "$b" >/dev/null 2>&1 || true
          say "installed $(cat "$d/commit")"
          ;;
        *) echo "mission status | start | stop | install <bundle>" >&2; exit 2 ;;
      esac
    '';
  };
in
  lib.mkIf (mission != "") {
    environment.systemPackages = [cli];
    # The Python environment and browser are built for an FHS system, as on the master.
    programs.nix-ld.enable = true;
    systemd.tmpfiles.rules = [
      "d ${dir} 0755 ${user} users -"
      "d ${state} 0755 root root -"
    ];
    systemd.services.homelab-mission = {
      description = "Mission mode: the homelab, here (page and FitFast)";
      after = ["network.target"];
      unitConfig.ConditionPathExists = "${dir}/current/env";
      serviceConfig = {
        User = user;
        Group = "users";
        ExecStart = run;
        Restart = "on-failure";
        RestartSec = 10;
        KillMode = "mixed";
        TimeoutStopSec = 30;
      };
    };
    systemd.services.homelab-mission-watch = {
      description = "Mission mode: undock when the master is out of sight, dock when it's back";
      serviceConfig = {
        Type = "oneshot";
        ExecStart = "${lib.getExe cli} watch";
      };
    };
    systemd.timers.homelab-mission-watch = {
      wantedBy = ["timers.target"];
      timerConfig = {
        OnBootSec = "1min";
        OnUnitActiveSec = "30s";
        AccuracySec = "5s";
      };
    };
  }
