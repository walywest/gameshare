#!/usr/bin/env bash
# Checks the page's QR encoder (the "// --- qr" block in index.html) against a real decoder:
# node runs that exact block for texts that need versions 1 to 10, writes each code as an image,
# and zbarimg must read the same text back. Needs node and zbarimg (zbar). Usage: server/web/qr-check.sh
set -euo pipefail
cd "$(dirname "$0")"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
sed -n '/^\/\/ --- qr:/,/^\/\/ --- \/qr/p' index.html > "$tmp/qr.js"
[ -s "$tmp/qr.js" ] || { echo "no QR block in index.html" >&2; exit 1; }
cat >> "$tmp/qr.js" <<'EOF'
const fs = require("fs");
const texts = ["http://192.168.1.11:8080/app", "hi"];
for (const n of [20, 40, 60, 75, 100, 120, 140, 160, 180]) texts.push(("http://example.lan/" + "x0Y-_é".repeat(60)).slice(0, n));
texts.forEach((t, i) => {
  const m = qrMatrix(t), n = m.length, s = 6, q = 4, w = (n + 2 * q) * s;
  const rows = [];
  for (let y = 0; y < w; y++) {
    const r = [];
    for (let x = 0; x < w; x++) {
      const my = Math.floor(y / s) - q, mx = Math.floor(x / s) - q;
      r.push(my >= 0 && my < n && mx >= 0 && mx < n && m[my][mx] ? 1 : 0);
    }
    rows.push(r.join(" "));
  }
  fs.writeFileSync(`${process.argv[2]}/${i}.pbm`, `P1\n${w} ${w}\n${rows.join("\n")}\n`);
  fs.writeFileSync(`${process.argv[2]}/${i}.txt`, t);
  console.log(`${i}: version ${(n - 17) / 4}, ${Buffer.byteLength(t)} bytes`);
});
EOF
node "$tmp/qr.js" "$tmp" > "$tmp/list"
fail=0
while read -r line; do
  i=${line%%:*}
  got=$(zbarimg -q --raw -Sbinary "$tmp/$i.pbm" 2>/dev/null || true)
  if [ "$got" = "$(cat "$tmp/$i.txt")" ]; then echo "ok   $line"; else echo "FAIL $line: read back '${got:0:40}'"; fail=1; fi
done < "$tmp/list"
exit $fail
