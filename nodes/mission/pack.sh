#!/usr/bin/env bash
# Pack the master's homelab for mission mode (nodes/mission.nix), as root on the
# master: its Go server, FitFast at the deployed commit, FitFast's Python
# environment and browser, and the environment FitFast runs with there. The
# bundle goes into the store and under the nodes service's roots, so its cache
# serves it (and the store paths it needs) to followers. Prints the bundle's path;
# on the follower: mission install <path>.
#
#   pack.sh [repo] [share]   (default /home/dumbledoor/gameshare, <repo>/games)
set -euo pipefail
repo=${1:-/home/dumbledoor/gameshare}
share=${2:-$repo/games}
roots=$share/.nodes/roots
owner=$(stat -c %U "$repo")
home=$(getent passwd "$owner" | cut -d: -f6)
git=(git -c safe.directory="$repo" -C "$repo")

t=$(mktemp -d /var/tmp/homelab-mission.XXXXXX)
trap 'rm -rf "$t"' EXIT
b=$t/bundle
mkdir -p "$b/repo" "$b/bin" "$b/camoufox/browsers/official"

commit=$("${git[@]}" rev-parse --short HEAD)
echo "$commit" > "$b/commit"
"${git[@]}" archive HEAD modules/fitfast | tar -x -C "$b/repo"
cp "$repo/.devenv/state/game-share-cd" "$b/bin/game-share"
cp -a "$repo/.devenv/state/venv" "$b/venv"

# Only FitFast, run directly in the environment below (no devenv on the follower).
cat > "$b/repo/homelab.json" <<'EOF'
{
  "services": {
    "fitfast": {
      "title": "FitFast downloader",
      "dir": "modules/fitfast",
      "run": ["python", "fitfast_web.py", "--host", "127.0.0.1", "--port", "8787"],
      "env": { "FITFAST_ROOT": "${ROOT}", "PYTHONUNBUFFERED": "1" },
      "port": 8787,
      "health": "/api/status",
      "busy": "/api/downloads/busy"
    }
  }
}
EOF

# The environment FitFast gets from devenv on the master, with the venv's place
# left as @VENV@ for the follower to fill in.
runuser -u "$owner" -- env -i HOME="$home" USER="$owner" XDG_RUNTIME_DIR="/run/user/$(id -u "$owner")" \
  PATH="/etc/profiles/per-user/$owner/bin:/run/current-system/sw/bin" \
  bash -c 'cd "$1" && devenv shell --no-tui --no-reload -- bash -c "env -0"' _ "$repo" > "$t/env0" 2> "$t/devenv.log"
venv=$repo/.devenv/state/venv
# Of devenv's PATH, only what FitFast runs (python, aria2c, unar and the basics);
# the compilers and editor tools there would triple what the follower must hold.
keep_path() {
  local out=() e es
  IFS=: read -ra es <<< "$1"
  for e in "${es[@]}"; do
    case $e in
      "$venv"/bin | *-python3-*-env/bin | *-aria2-*/bin | *-unar-*/bin | *-coreutils-*/bin | *-findutils-*/bin | \
        *-gnused-*/bin | *-gnugrep-*/bin | *-gawk-*/bin | *-gnutar-*/bin | *-gzip-*/bin | *-bzip2-*/bin | \
        *-xz-*/bin | *-bash-[0-9]*/bin) out+=("$e") ;;
    esac
  done
  out+=(/run/current-system/sw/bin)
  (IFS=:; echo "${out[*]}")
}
: > "$b/env"
while IFS= read -r -d '' kv; do
  k=${kv%%=*} v=${kv#*=}
  [ "$k" = PATH ] && v=$(keep_path "$v")
  case $k in
    PATH | NIX_LD_LIBRARY_PATH | FITFAST_* | SSL_CERT_FILE | NIX_SSL_CERT_FILE | LOCALE_ARCHIVE | TZDIR)
      printf 'export %s=%q\n' "$k" "${v//$venv/@VENV@}" >> "$b/env" ;;
  esac
done < "$t/env0"
grep -q '^export PATH=' "$b/env" || { echo "pack: no PATH from devenv (see $t/devenv.log)" >&2; exit 1; }

# Every store path the environment and the venv point at.
{
  grep -oE '/nix/store/[a-z0-9]{32}-[^/:"'"'"' ]+' "$b/env"
  find "$b/venv" -maxdepth 3 -type l -lname '/nix/store/*' -exec readlink {} \; | grep -oE '/nix/store/[a-z0-9]{32}-[^/]+'
  grep -oE '/nix/store/[a-z0-9]{32}-[^/ ]+' "$b/venv/pyvenv.cfg" || true
} | sort -u > "$b/paths.txt"
while read -r p; do [ -e "$p" ] || { echo "pack: $p isn't in the store" >&2; exit 1; }; done < "$b/paths.txt"

# FitFast's browser: only the version camoufox uses.
cf=$home/.cache/camoufox
active=$(sed -n 's/.*"active_version": *"\([^"]*\)".*/\1/p' "$cf/config.json")
# Everything at its top but the browsers, dotfiles included: without .0.5_FLAG
# camoufox takes the folder for an old layout and tries to wipe it.
find "$cf" -mindepth 1 -maxdepth 1 ! -name browsers -exec cp -a {} "$b/camoufox/" \;
cp -a "$cf/$active" "$b/camoufox/$active"

tar -cf "$t/homelab-mission-$commit.tar" -C "$b" .
f=$(nix-store --add "$t/homelab-mission-$commit.tar")

# Roots for the nodes service's cache: the bundle and what it needs.
find "$roots" -maxdepth 1 -name 'mission*' -type l -delete
nix-store --add-root "$roots/mission" --realise "$f" > /dev/null
i=0
while read -r p; do nix-store --add-root "$roots/mission-$i" --realise "$p" > /dev/null; i=$((i + 1)); done < "$b/paths.txt"
chown -h "$owner":users "$roots"/mission*
curl -fsS -m 60 -X POST http://127.0.0.1:8080/api/services/nodes/restart > /dev/null || echo "pack: restart the nodes service to serve it" >&2
echo "$f"
