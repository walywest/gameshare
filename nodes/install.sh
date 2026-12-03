# homelab-install: runs on tty1 of a machine booted from the follower stick.
#
# 1. Find the homelab (HOMELAB_MASTER, host:port) and pick the disk: the largest
#    internal one, not USB, of 32 GB or more.
# 2. Say hello. The master registers the machine, builds its system, and answers with
#    a plan: its name, its system and disk script (store paths), and the cache URL.
#    "hold" means don't install (already a follower, cancelled, or failed to build).
# 3. Count down, so whoever stands at the machine can stop it (any key); the page's
#    Cancel stops it too.
# 4. Erase and partition the disk (disko), copy the system from the master's store
#    straight onto it, install the bootloader, reboot.
# Every step is reported to the master. If one fails, the machine stays up with SSH.
# (writeShellApplication adds errexit, nounset and pipefail.)

master=${HOMELAB_MASTER:?}
wifi=${HOMELAB_WIFI:-}
api="http://$master/svc/nodes/api"
host=${master%%:*}
mac="" ip="" step="start" shown=""

say() { printf '%s\n' "$@"; }
# say once: the same message on every poll would scroll the screen away
note() { if [ "$1" != "$shown" ]; then say "$1"; shown=$1; fi; }
post() { curl -fsS -m 30 -H 'Content-Type: application/json' --data-binary "$2" "$api/$1"; }
# report <step> <message> [done] [total]: prints the master's reply, never fails
report() {
  step=$1
  post progress "$(jq -cn --arg mac "$mac" --arg step "$1" --arg message "$2" \
    --argjson 'done' "${3:-0}" --argjson total "${4:-0}" '{$mac, $step, $message, $done, $total}')" 2>/dev/null || true
}
fail() {
  trap - ERR
  say "" "FAILED while $step: $*"
  report failed "$step: $*" >/dev/null
  say "Nothing more happens here. SSH is open for a look: root@${ip:-this machine}"
  exec sleep infinity
}
trap 'fail "a command failed (line $LINENO)"' ERR

printf '\033[2J\033[H'  # clear the screen
say "MyHomeLab follower installer" "" "This machine is going to join the homelab at $master." ""

# ── network ──────────────────────────────────────────────────────────────────
until route=$(ip -j route get "$host" 2>/dev/null) && [ -n "$(jq -r '.[0].prefsrc // empty' <<<"$route")" ]; do
  if [ -n "$wifi" ]; then
    note "Waiting for the network: Wi-Fi \"$wifi\", or an Ethernet cable."
  else
    note "Waiting for the network. Plug this machine into Ethernet."
  fi
  sleep 5
done
dev=$(jq -r '.[0].dev' <<<"$route")
ip=$(jq -r '.[0].prefsrc' <<<"$route")
mac=$(cat "/sys/class/net/$dev/address")
say "Network: $ip on $dev ($mac)."

# ── the disk ─────────────────────────────────────────────────────────────────
stick=$(lsblk -no PKNAME "$(findmnt -no SOURCE /iso 2>/dev/null)" 2>/dev/null | head -1 || true)
disks=$(lsblk -J -b -d -o NAME,PATH,SIZE,TYPE,TRAN,RM,RO,MODEL)
target=$(jq -r --arg stick "$stick" --argjson min $((32 * 1024 ** 3)) '
  [.blockdevices[] | select(.type == "disk" and .tran != "usb" and (.rm | not) and (.ro | not)
     and .name != $stick and .size >= $min and (.name | test("^(loop|zram|sr|ram)") | not))]
  | max_by(.size) // empty | .path' <<<"$disks")
[ -n "$target" ] || fail "no internal disk of 32 GB or more to install on"
model=$(jq -r --arg p "$target" '.blockdevices[] | select(.path == $p) | (.model // "" | sub("^\\s+"; "") | sub("\\s+$"; ""))' <<<"$disks")
size=$(jq -r --arg p "$target" '.blockdevices[] | select(.path == $p) | .size' <<<"$disks")
# A stable name for it, so the plan can't hit another disk if names shift on reboot.
byid=$(find -L /dev/disk/by-id -samefile "$target" ! -name '*-part*' 2>/dev/null | grep -v -E '/(wwn|nvme-eui)' | sort | head -1 || true)
disk=${byid:-$target}
human=$(numfmt --to=iec --suffix=B "$size")
what=${model:+$model, }$human
say "Disk to install on: $what ($disk)."

facts=$(jq -cn --arg mac "$mac" --arg ip "$ip" --arg path "$disk" --arg model "$model" --argjson size "$size" \
  --arg cpu "$(grep -m1 'model name' /proc/cpuinfo | cut -d: -f2- | sed 's/^ *//' || true)" \
  --argjson ram "$(awk '/MemTotal/ {print $2 * 1024}' /proc/meminfo)" --argjson disks "$disks" \
  '{stage: "stick", $mac, $ip, target: {$path, $model, $size}, $cpu, $ram, disks: $disks.blockdevices}')

# ── hello, plan, countdown ───────────────────────────────────────────────────
while :; do
  step="waiting for the homelab"
  if ! reply=$(post hello "$facts" 2>/dev/null); then
    note "Waiting for the homelab at $master..."
    sleep 5
    continue
  fi
  action=$(jq -r '.action' <<<"$reply")
  note "$(jq -r '.message // ""' <<<"$reply")"
  if [ "$action" = hold ] && [ "$(jq -r '.retry // false' <<<"$reply")" != true ]; then
    exec sleep infinity
  fi
  if [ "$action" != install ]; then
    sleep 5
    continue
  fi

  name=$(jq -r '.plan.name' <<<"$reply")
  system=$(jq -r '.plan.system' <<<"$reply")
  disko=$(jq -r '.plan.disko' <<<"$reply")
  cache=$(jq -r '.plan.cache' <<<"$reply")
  seconds=$(jq -r '.plan.countdown // 60' <<<"$reply")
  say "" "EVERYTHING on $what ($disk) will be ERASED." \
    "Press any key to stop it. Cancel on the homelab page stops it too." ""
  cancelled=""
  for ((left = seconds; left > 0; left--)); do
    printf '\rErasing in %3d s ' "$left"
    if ((left % 5 == 0 || left == seconds)) &&
      [ "$(report countdown "erasing $disk in ${left}s" | jq -r '.cancel // false' 2>/dev/null)" = true ]; then
      cancelled="on the homelab page"
      break
    fi
    if read -rsn1 -t 1 _; then
      cancelled="at the machine"
      report cancelled "cancelled at the machine" >/dev/null
      break
    fi
  done
  printf '\n'
  if [ -z "$cancelled" ]; then
    break
  fi
  shown=""
  note "Cancelled $cancelled. Nothing was erased. Retry on the page starts again; or just turn it off."
done

# ── install ──────────────────────────────────────────────────────────────────
report partitioning "erasing and partitioning $disk" >/dev/null
say "Erasing and partitioning $disk..."
nix copy --from "$cache" "$disko"
"$disko"

total=$(nix path-info --store "$cache" -S "$system" | awk '{print $2}')
report copying "copying the system from the homelab" 0 "$total" >/dev/null
say "Copying the system from the homelab ($(numfmt --to=iec --suffix=B "$total"))..."
(
  while sleep 5; do
    report copying "copying the system from the homelab" "$(du -sb /mnt/nix/store 2>/dev/null | cut -f1 || echo 0)" "$total" >/dev/null
  done
) &
ticker=$!
nix copy --from "$cache" --to "local?root=/mnt" "$system"
kill "$ticker" 2>/dev/null || true

report installing "installing the bootloader" >/dev/null
say "Installing the bootloader..."
nixos-install --root /mnt --system "$system" --no-root-passwd --no-channel-copy
# The follower's Wi-Fi password: on its disk, never in its store (wifi-follower.nix).
if [ -e /etc/homelab-wifi.secrets ]; then
  install -m 600 /etc/homelab-wifi.secrets /mnt/etc/homelab-wifi.secrets
  say "Wi-Fi \"$wifi\" set up for the follower."
fi

report rebooting "installed; rebooting into $name" >/dev/null
say "" "Installed. This machine is now $name." "Take the stick out: it reboots in 15 s."
sleep 15
systemctl reboot
