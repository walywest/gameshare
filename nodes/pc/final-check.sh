#!/usr/bin/env bash
# On the homelab, as root: run.sh's own preflight checks that need no PC (the stick does the
# disk checks at go). Uses run.sh's functions, so it checks exactly what the real run will.
set -u
cd /var/lib/homelab-pc
PC_SOURCE_ONLY=1 . ./run.sh
bad=0
rm -f "$D/phone.ls.json"
(phone_env && "$RC" lsjson "$REM") >"$D/phone.ls.json" 2>/dev/null || { echo "BAD: can't list the phone"; bad=1; }
if plan >"$D/plan.tsv" 2>"$D/plan.problems"; then
  echo "plan: OK, $(wc -l <"$D/plan.tsv") items to restore"
else
  echo "BAD plan:"; sed 's/^/  /' "$D/plan.problems"; bad=1
fi
awk -F'\t' '{c[$1]++} END {for (k in c) printf "  %s: %d\n", k, c[k]}' "$D/plan.tsv"
python3 - "$MIG/manifest.json" "$GAMES/manifest.json" <<'PY'
import json, sys
for f in sys.argv[1:]:
    it = json.load(open(f))["items"]
    tot = sum(v.get("packed", 0) for v in it.values())
    print(f"  {f.split('/')[-2]}: {len(it)} items, {tot / 2**30:.1f} GiB stored")
PY
if (cd "$PCD" && sha256sum -c --quiet system.tar.zst.sha256) >/dev/null 2>&1; then
  echo "system image: checksum OK"
else
  echo "BAD: system.tar.zst doesn't match its checksum"; bad=1
fi
case $(head -c 3 "$PCD/password.hash" 2>/dev/null) in
'$6$' | '$y$') echo "password hash: present" ;;
*) echo "BAD: no password hash"; bad=1 ;;
esac
echo "mode: $(cat "$D/mode"), state: $(cat "$STATE" 2>/dev/null || echo none)"
echo "homelab free: $(df -h --output=avail / | tail -1)"
[ $bad = 0 ] && echo "ALL GREEN" || echo "NOT READY"
