#!/usr/bin/env bash
# On the homelab, as root: open a foot window on dumbledoor's Hyprland that attaches to the
# root tmux session `claude` (su asks for root's password there).
set -u
sig=$(ls -t /run/user/1000/hypr/ | head -1)
hc() { runuser -u dumbledoor -- env XDG_RUNTIME_DIR=/run/user/1000 HYPRLAND_INSTANCE_SIGNATURE="$sig" hyprctl "$@"; }
hc eval 'hl.exec_cmd("foot -T claude-homelab su -l root -c /root/attach")' 2>&1 ||
  hc dispatch 'hl.dsp.exec_cmd("foot -T claude-homelab su -l root -c /root/attach")' 2>&1
sleep 3
hc clients 2>&1 | grep -c "title: claude-homelab"
