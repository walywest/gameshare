#!/usr/bin/env bash
# One-off for 2026-12-08: once the archive agent has FC 27 safe, stop it (its Witcher copy
# through WSL's /mnt/c runs at ~40 MB/s) and copy The Witcher 3 with games-copy.sh instead.
set -u
here=$(dirname "$(readlink -f "$0")")
until journalctl --user -u pc-games --no-pager -o cat | grep -q "game-fc27: safe"; do
  if journalctl --user -u pc-games --no-pager -o cat | grep -qE "game-fc27: .*(failed|not safe|mismatch)"; then
    echo "FC 27 did not come out safe; leaving the agent to retry it"
    exit 1
  fi
  sleep 10
done
echo "$(date +%T) FC 27 safe; stopping the agent before its Witcher copy"
systemctl --user stop pc-games
ssh homelab "rm -f /home/dumbledoor/gameshare/games/.pc/games/game-witcher3.tar.zst.part"
exec bash "$here/games-copy.sh" "The Witcher 3 - Remastered"
