#!/usr/bin/env bash
# On the homelab, as root: a Claude session in tmux that watches the PC migration.
# Expects in /root/agent-in: claude (binary), branch.bundle, LIVE.md, memory/, session.jsonl,
# credentials.json, claude.json.
set -euo pipefail
IN=/root/agent-in
W=/root/pc-migration
mkdir -p /root/.local/bin /root/.claude
install -m 755 "$IN/claude" /root/.local/bin/claude
[ -e /root/.local/tmux ] || nix build nixpkgs#tmux -o /root/.local/tmux
TMUX_BIN=/root/.local/tmux/bin/tmux

if [ ! -d "$W/.git" ]; then
  git clone -q -b worktree-migration-archive "$IN/branch.bundle" "$W"
fi
install -m 600 "$IN/LIVE.md" "$W/LIVE.md"
mkdir -p "$W/.context" && install -m 600 "$IN/session.jsonl" "$W/.context/session.jsonl"
printf 'LIVE.md\n.context/\n' >>"$W/.git/info/exclude"

MEM=/root/.claude/projects/-root-pc-migration/memory
mkdir -p "$MEM" && cp "$IN"/memory/*.md "$MEM/"
install -m 600 "$IN/credentials.json" /root/.claude/.credentials.json
install -m 600 "$IN/claude.json" /root/.claude.json
cat >/root/.claude/settings.json <<'EOF'
{
  "env": { "DISABLE_AUTOUPDATER": "1" },
  "permissions": {
    "allow": [
      "Read", "Glob", "Grep", "Monitor",
      "Bash(tail:*)", "Bash(cat:*)", "Bash(grep:*)", "Bash(head:*)", "Bash(ls:*)", "Bash(wc:*)",
      "Bash(df:*)", "Bash(date:*)", "Bash(journalctl:*)", "Bash(systemctl status:*)"
    ]
  }
}
EOF

cat >/root/attach <<EOF
#!/usr/bin/env bash
exec $TMUX_BIN attach -t claude
EOF
chmod 755 /root/attach

PROMPT='Read LIVE.md now, then nodes/pc/HANDOFF.md and your memory. Then start following the install live as LIVE.md says, keep a short running status, and wait for the owner.'
if ! $TMUX_BIN has-session -t claude 2>/dev/null; then
  $TMUX_BIN new-session -d -s claude -x 200 -y 50 -c "$W" \
    "PATH=/root/.local/bin:/root/.local/tmux/bin:\$PATH; /root/.local/bin/claude $(printf %q "$PROMPT"); exec bash -l"
fi
sleep 8
$TMUX_BIN capture-pane -pt claude | grep -v '^\s*$' | tail -15
