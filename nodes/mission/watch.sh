# The mission watcher (nodes/mission.nix), every 30 s as root on a follower.
# Wrapped by mission.nix, which sets MASTER, NAME, HOME_SSID, DIR (the bundle's
# folder) and STATE, and puts curl, jq, nmcli and systemctl on PATH.
#
# In sight of the master: check in (POST /svc/nodes/api/nodes/<name>/mission)
# with this follower's FitFast queue and the inbox items it took, then hand what's
# still in its inbox (downloads and actions sent from the homelab page) to the
# local FitFast. The homelab here runs while it has something to do: work from
# the page, or unfinished downloads. Once there's none it stops, unless it was
# started by hand.
# Out of sight: no check-in. The homelab here starts after a minute on another
# network (or ten on the home one), and at once if downloads are unfinished.
#
# State in $STATE: where (home|away), fails, paused (`mission stop`; cleared by
# `mission start`, new work from the page, or a move between home and away),
# manual (`mission start`), downloads.json (the last queue seen), taken.json and
# failed.json (inbox items handed over, until the master has heard), took (when).
set -u
svc=homelab-mission.service
api=${MISSION_API:-http://127.0.0.1:8080/svc/fitfast/api}   # set by the tests
snap=$STATE/downloads.json

say() { echo "mission: $*"; logger -t homelab-mission "$*" 2>/dev/null || true; }
running() { systemctl -q is-active "$svc"; }
start() {
  [ -e "$DIR/current/env" ] || return 0
  running && return 0
  systemctl start "$svc" && say "$1 (http://localhost:8080)"
}
where() {
  if [ "$(cat "$STATE/where" 2>/dev/null)" != "$1" ]; then
    echo "$1" > "$STATE/where"
    rm -f "$STATE/paused"
  fi
}
ensure() { [ -s "$1" ] || echo "$2" > "$1"; }
push() { # push <file> <json value>: append to a JSON array file
  jq -c --argjson v "$2" '. + [$v]' "$1" > "$1.tmp" && mv "$1.tmp" "$1"
}
ensure "$STATE/taken.json" '[]'
ensure "$STATE/failed.json" '[]'

# The local FitFast's queue when it answers; the last one seen otherwise.
fresh=""
if running && d=$(curl -fsS -m 5 "$api/downloads" 2>/dev/null) && jq -e '.games' > /dev/null 2>&1 <<< "$d"; then
  printf '%s' "$d" > "$snap.tmp" && mv "$snap.tmp" "$snap"
  fresh=1
fi
ensure "$snap" '{"games":[]}'
unfinished=$(jq '[.games[]? | select(.state | IN("queued", "scraping", "downloading", "extracting", "paused"))] | length' "$snap" 2> /dev/null || echo 0)

report() {
  local was=false
  running && was=true
  jq -c -n --arg commit "$(cat "$DIR/current/commit" 2> /dev/null)" --argjson running "$was" \
    --slurpfile d "$snap" --slurpfile taken "$STATE/taken.json" --slurpfile failed "$STATE/failed.json" \
    '{commit: $commit, running: $running, speed: ($d[0].speed // 0), taken: $taken[0], failed: $failed[0],
      downloads: [$d[0].games[]? | {id, title, state, completed, total, speed, folder, message, error, counts,
                                    reverse, parts: (.parts | length)}]}' |
    curl -fsS -m 15 -H 'Content-Type: application/json' --data-binary @- \
      "http://$MASTER/svc/nodes/api/nodes/$NAME/mission"
}

# Hands one inbox item to the local FitFast. Fails (to retry next time) only
# when FitFast didn't answer; an answer that refuses it goes back as failed.
apply() {
  local it=$1 id kind label code out=$STATE/apply.out game act
  id=$(jq -r .id <<< "$it")
  kind=$(jq -r .kind <<< "$it")
  label=$(jq -r '.label // .game // ""' <<< "$it")
  if [ "$kind" = download ]; then
    code=$(jq -c '{text, extract, delete_archives, reverse: (.reverse // false)}' <<< "$it" |
      curl -sS -m 30 -o "$out" -w '%{http_code}' -H 'Content-Type: application/json' --data-binary @- \
        "$api/downloads") || code=000
  else
    game=$(jq -r .game <<< "$it")
    act=$(jq -r .act <<< "$it")
    if ! [[ $game =~ ^[A-Za-z0-9_-]{6,40}$ ]] || ! [[ $act =~ ^(pause|resume|retry|remove)$ ]]; then
      echo '{"error": "bad action"}' > "$out"
      code=400
    elif [ "$act" = remove ]; then
      code=$(curl -sS -m 15 -o "$out" -w '%{http_code}' -X DELETE "$api/downloads/$game") || code=000
    else
      code=$(curl -sS -m 15 -o "$out" -w '%{http_code}' -H 'Content-Type: application/json' -d '{}' \
        "$api/downloads/$game/$act") || code=000
    fi
  fi
  case $code in
    2??)
      push "$STATE/taken.json" "$(jq -n --arg id "$id" '$id')"
      date +%s > "$STATE/took"
      if [ "$kind" = download ]; then say "took a download from the homelab: $label"; fi
      ;;
    4??)
      push "$STATE/failed.json" "$(jq -c -n --arg id "$id" --arg code "$code" --slurpfile o "$out" \
        '{id: $id, error: ($o[0].error // ("FitFast answered " + $code))}' 2> /dev/null ||
        jq -c -n --arg id "$id" --arg code "$code" '{id: $id, error: ("FitFast answered " + $code)}')"
      say "FitFast refused $kind $label ($code)"
      ;;
    *) return 1 ;;
  esac
}

if v=$(curl -fsS -m 4 "http://$MASTER/api/version" 2> /dev/null) && grep -q '"commit"' <<< "$v"; then
  where home
  echo 0 > "$STATE/fails"
  inbox=""
  if resp=$(report); then
    echo '[]' > "$STATE/taken.json"
    echo '[]' > "$STATE/failed.json"
    inbox=$(jq -c '.inbox[]?' <<< "$resp")
  fi
  if [ -n "$inbox" ]; then
    rm -f "$STATE/paused"
    start "the homelab sent downloads here: started"
    if curl -fsS -m 4 "$api/status" > /dev/null 2>&1; then
      while IFS= read -r it; do
        apply "$it" || break
      done <<< "$inbox"
    fi
  fi
  took=$(cat "$STATE/took" 2> /dev/null || echo 0)
  if running; then
    # Stop only when sure: FitFast answered with nothing left, nothing waits in
    # the inbox, and a link check started lately has had time to queue.
    if [ ! -e "$STATE/manual" ] && [ -n "$fresh" ] && [ "$unfinished" = 0 ] && [ -z "$inbox" ] && [ -n "${resp:-}" ] &&
      [ $(($(date +%s) - took)) -gt 300 ]; then
      systemctl stop "$svc" && say "docked: nothing left to download here, stopped"
    fi
  elif [ "$unfinished" -gt 0 ] && [ ! -e "$STATE/paused" ]; then
    start "unfinished downloads here: started"
  fi
else
  n=$(($(cat "$STATE/fails" 2> /dev/null || echo 0) + 1))
  echo "$n" > "$STATE/fails"
  ssid=$(nmcli -t -f active,ssid dev wifi 2> /dev/null | sed -n 's/^yes://p' | head -1)
  limit=${MISSION_AWAY_CHECKS:-2}
  [ -n "$HOME_SSID" ] && [ "$ssid" = "$HOME_SSID" ] && limit=${MISSION_HOME_CHECKS:-20}
  [ "$n" -ge "$limit" ] && where away   # not for a blip, like the master restarting
  if [ ! -e "$STATE/paused" ]; then
    if [ "$unfinished" -gt 0 ]; then
      start "undocked with unfinished downloads: started"
    elif [ "$n" -ge "$limit" ]; then
      start "undocked: no master for $n checks, the homelab runs here"
    fi
  fi
fi
