"""Settings, small file helpers, the cache's signing key, and USB sticks.

Everything here runs as the homelab user: nothing needs root. Writing a stick does,
and goes through the NixOS unit (modules/nixos), gated by the root password.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import time
from pathlib import Path

REPO = Path(os.environ.get("NODES_REPO") or Path(__file__).resolve().parents[3])
FLAKE = REPO / "nodes"
STATE = Path(os.environ.get("NODES_STATE") or "/tmp/homelab-nodes")
# The nixpkgs to build with: "flake:nixpkgs" on the box (the running system's own, so a
# follower is made of packages the master already has); empty means nodes/flake.lock.
NIXPKGS = os.environ.get("NODES_NIXPKGS", "")
# host:port of the homelab page, as followers reach it. Empty: this box's LAN address.
MASTER = os.environ.get("NODES_MASTER", "")
HOMELAB_PORT = os.environ.get("NODES_HOMELAB_PORT", "8080")
MIN_FREE = int(os.environ.get("NODES_MIN_FREE", str(8 << 30)))
COUNTDOWN_S = int(os.environ.get("NODES_COUNTDOWN", "60"))

KEY_NAME = "homelab-1"
NIX_FLAGS = ["--extra-experimental-features", "nix-command flakes"]


def tool(name: str) -> str:
    """A program from PATH, or from the system profiles (a service's PATH is short)."""
    found = shutil.which(name)
    if found:
        return found
    for d in ("/run/current-system/sw/bin", "/nix/var/nix/profiles/default/bin"):
        if os.access(f"{d}/{name}", os.X_OK):
            return f"{d}/{name}"
    return name


def write_json(path: Path, data) -> None:
    """Written whole or not at all."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=1))
    os.replace(tmp, path)


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def master_address() -> str:
    """host:port followers use to reach the homelab: the address of the interface
    that routes out (no packet is sent), and the page's port."""
    if MASTER:
        return MASTER
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))
        host = s.getsockname()[0]
    finally:
        s.close()
    return f"{host}:{HOMELAB_PORT}"


def nix_free() -> int:
    p = Path("/nix/store")
    return shutil.disk_usage(p if p.exists() else "/").free


# ── the cache's signing key ──────────────────────────────────────────────────
# harmonia (cache.py) signs what it serves with it; the stick and the followers trust
# its public half, which is baked into them. Only this user can read the secret half.

def ensure_key(state: Path) -> str:
    """The public key, made on first use. Safe to race: the first link wins."""
    sec, pub = state / "cache-key.sec", state / "cache-key.pub"
    if not sec.exists():
        state.mkdir(parents=True, exist_ok=True)
        out = subprocess.run([tool("nix"), *NIX_FLAGS, "key", "generate-secret", "--key-name", KEY_NAME],
                             capture_output=True, text=True, timeout=60, check=True).stdout
        tmp = state / f".cache-key.{os.getpid()}.{time.time_ns()}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(out.strip())
        try:
            os.link(tmp, sec)
        except FileExistsError:
            pass
        finally:
            tmp.unlink()
    if not pub.exists():
        out = subprocess.run([tool("nix"), *NIX_FLAGS, "key", "convert-secret-to-public"],
                             input=sec.read_text(), capture_output=True, text=True, timeout=60,
                             check=True).stdout
        pub.write_text(out.strip() + "\n")
    return pub.read_text().strip()


# ── USB sticks in this box ───────────────────────────────────────────────────

SYSTEM_MOUNTS = ("/", "/boot", "/nix", "/nix/store", "/home", "[SWAP]")


def _mounts(dev: dict) -> list[str]:
    found = [m for m in dev.get("mountpoints") or [] if m]
    for child in dev.get("children") or []:
        found += _mounts(child)
    return found


def sticks(lsblk_json: str | None = None) -> list[dict]:
    """Whole disks on USB, with what's mounted from them. One holding a system
    mount (/, /boot, /nix, swap) is marked, and the NixOS unit refuses it too."""
    if lsblk_json is None:
        lsblk_json = subprocess.run([tool("lsblk"), "-J", "-b", "-o",
                                     "NAME,PATH,SIZE,TYPE,TRAN,RM,MODEL,VENDOR,MOUNTPOINTS"],
                                    capture_output=True, text=True, timeout=20, check=True).stdout
    out = []
    for d in json.loads(lsblk_json).get("blockdevices", []):
        if d.get("type") != "disk" or d.get("tran") != "usb":
            continue
        mounts = _mounts(d)
        out.append({
            "path": d.get("path") or f"/dev/{d.get('name')}",
            "size": int(d.get("size") or 0),
            "model": " ".join(x.strip() for x in (d.get("vendor"), d.get("model")) if x and x.strip()) or "USB disk",
            "mounted": mounts,
            "system": any(m in SYSTEM_MOUNTS for m in mounts),
        })
    return out
