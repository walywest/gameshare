#!/usr/bin/env python3
"""homelab-power: the screen goes dark after a minute without input, and the
machine saves energy whenever nobody needs it. Nothing ever sleeps: the box
stays reachable, it just runs leaner.

Every few seconds it looks at:
  input    any event on /dev/input/event* (keyboard, touchpad, mouse, touchscreen)
  lid      /proc/acpi/button/lid/*/state
  cpu      share of all cores busy since the last look (/proc/stat)
  network  bytes in and out on every interface but lo (/proc/net/dev)

Screen: the backlight goes off (bl_power) after SCREEN_OFF_S without input, or
while the lid is shut, and on again at the next input with the lid open.

Power: 'balanced' while busy (input in the last BUSY_INPUT_S, cpu over CPU_BUSY,
network over NET_BUSY: downloads, transfers, builds, the 05:00 upgrade);
'power-saver' once none of that happened for QUIET_S. Through
power-profiles-daemon, or the CPUs' energy_performance_preference without it.
Busy switches at once; quiet only after the wait, so a pause in a download
doesn't flap it.

State for anyone curious: /run/homelab-power/state.json. Runs as root.
Standard library only.
"""
from __future__ import annotations

import glob
import json
import os
import select
import shutil
import subprocess
import sys
import time

SCREEN_OFF_S = int(os.environ.get("POWER_SCREEN_OFF_S", 60))
BUSY_INPUT_S = int(os.environ.get("POWER_BUSY_INPUT_S", 300))
QUIET_S = int(os.environ.get("POWER_QUIET_S", 180))
CPU_BUSY = float(os.environ.get("POWER_CPU_BUSY", 0.25))          # share of all cores
NET_BUSY = float(os.environ.get("POWER_NET_BUSY", 1_000_000))     # bytes/s, in + out
TICK_S = 5.0
STATE = "/run/homelab-power/state.json"


def log(msg: str) -> None:
    print(msg, flush=True)


def read(path: str) -> str:
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""


def write(path: str, value: str) -> bool:
    try:
        with open(path, "w") as f:
            f.write(value)
        return True
    except OSError:
        return False


def cpu_times() -> tuple[int, int]:
    f = read("/proc/stat").split("\n", 1)[0].split()[1:]
    v = [int(x) for x in f]
    idle = v[3] + (v[4] if len(v) > 4 else 0)
    return sum(v), idle


def net_bytes() -> int:
    total = 0
    for line in read("/proc/net/dev").splitlines()[2:]:
        name, _, rest = line.partition(":")
        if name.strip() == "lo":
            continue
        f = rest.split()
        if len(f) >= 9:
            total += int(f[0]) + int(f[8])
    return total


def lid_closed() -> bool:
    return any("closed" in read(p) for p in glob.glob("/proc/acpi/button/lid/*/state"))


class Inputs:
    """Open input devices, reopened every minute so plugged-in ones count too."""

    def __init__(self) -> None:
        self.fds: dict[str, int] = {}
        self.scanned = 0.0

    def scan(self) -> None:
        self.scanned = time.monotonic()
        now = set(glob.glob("/dev/input/event*"))
        for p in list(self.fds):
            if p not in now:
                os.close(self.fds.pop(p))
        for p in now - set(self.fds):
            try:
                self.fds[p] = os.open(p, os.O_RDONLY | os.O_NONBLOCK)
            except OSError:
                pass

    def wait(self, timeout: float) -> bool:
        """True if any input came within timeout."""
        if time.monotonic() - self.scanned > 60:
            self.scan()
        if not self.fds:
            time.sleep(timeout)
            return False
        r, _, _ = select.select(list(self.fds.values()), [], [], timeout)
        for fd in r:
            try:
                while os.read(fd, 4096):
                    pass
            except BlockingIOError:
                pass
            except OSError:  # unplugged
                for p, f in list(self.fds.items()):
                    if f == fd:
                        os.close(self.fds.pop(p))
        return bool(r)


class Power:
    def __init__(self) -> None:
        self.ppd = shutil.which("powerprofilesctl")
        self.current = ""

    def set(self, busy: bool) -> None:
        want = "balanced" if busy else "power-saver"
        if want == self.current:
            return
        ok = False
        if self.ppd:
            ok = subprocess.run([self.ppd, "set", want], capture_output=True).returncode == 0
        if not ok:
            epp = "balance_performance" if busy else "power"
            ok = any([write(p, epp) for p in
                      glob.glob("/sys/devices/system/cpu/cpu*/cpufreq/energy_performance_preference")])
        if ok:
            log(f"power: {want}")
            self.current = want


def screen(on: bool) -> None:
    for d in glob.glob("/sys/class/backlight/*"):
        write(d + "/bl_power", "0" if on else "4")


def main() -> int:
    inputs, power = Inputs(), Power()
    inputs.scan()
    last_input = last_busy = time.monotonic()
    screen_on = True
    screen(True)
    t0, i0 = cpu_times()
    n0, at0 = net_bytes(), time.monotonic()
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    log(f"homelab-power: screen off after {SCREEN_OFF_S} s without input; power-saver after {QUIET_S} s quiet; "
        f"{'power-profiles-daemon' if power.ppd else 'energy_performance_preference'}; {len(inputs.fds)} input devices")
    while True:
        touched = inputs.wait(TICK_S)
        now = time.monotonic()
        if touched:
            last_input = now
        t1, i1 = cpu_times()
        cpu = 1 - (i1 - i0) / max(1, t1 - t0)
        t0, i0 = t1, i1
        n1 = net_bytes()
        net = (n1 - n0) / max(0.1, now - at0)
        n0, at0 = n1, now
        closed = lid_closed()

        want_on = not closed and now - last_input < SCREEN_OFF_S
        if want_on != screen_on:
            screen(want_on)
            screen_on = want_on
            log(f"screen: {'on' if want_on else 'off (lid shut)' if closed else 'off'}")

        reasons = [r for r, hit in (("input", now - last_input < BUSY_INPUT_S), ("cpu", cpu > CPU_BUSY),
                                    ("network", net > NET_BUSY)) if hit]
        if reasons:
            last_busy = now
        power.set(now - last_busy < QUIET_S)
        write(STATE + ".tmp", json.dumps({
            "screen": "on" if screen_on else "off", "lid": "closed" if closed else "open",
            "profile": power.current, "busy": reasons, "cpu": round(cpu, 3), "net": int(net),
            "idleInput": int(now - last_input), "quietFor": int(now - last_busy), "at": time.time()}))
        os.replace(STATE + ".tmp", STATE)


if __name__ == "__main__":
    import signal
    signal.signal(signal.SIGTERM, lambda *_: (screen(True), sys.exit(0)))  # stopped: leave the screen on
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        screen(True)
