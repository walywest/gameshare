"""Tests for the nodes service, with a fake nix, nix-store and lsblk on PATH.
Nothing here builds anything real or touches a disk.

    cd modules/nodes && python -m unittest discover tests
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from nodesvc import service as S  # noqa: E402
from nodesvc import util as U  # noqa: E402
from nodesvc.server import make_handler  # noqa: E402

FAKE_NIX = r'''#!/usr/bin/env python3
"""Fake nix: build makes store-like dirs and out-links; key prints fake keys."""
import hashlib, json, os, sys
args = sys.argv[1:]
while args and args[0] == "--extra-experimental-features":
    args = args[2:]
log = os.environ["FAKE_LOG"]
if args[:2] == ["key", "generate-secret"]:
    print("homelab-1:SECRET"); sys.exit(0)
if args[:2] == ["key", "convert-secret-to-public"]:
    print("homelab-1:PUBLIC"); sys.exit(0)
assert args[0] == "build", args
link = args[args.index("--out-link") + 1]
attrs = [a.split("#", 1)[1] for a in args if a.startswith("path:")]
env = {k: v for k, v in os.environ.items() if k.startswith("HOMELAB_")}
with open(log, "a") as f:
    f.write(json.dumps({"attrs": attrs, "env": env, "override": "--override-input" in args}) + "\n")
print("building '/nix/store/x.drv'...")
fail = os.environ.get("FAKE_FAIL", "")
if fail and fail in attrs:
    print("error: builder for '/nix/store/x.drv' failed with exit code 1"); sys.exit(1)
store = os.environ["FAKE_STORE"]
for i, a in enumerate(attrs):
    h = hashlib.sha256(json.dumps([a, env.get("HOMELAB_NODE"), env.get("HOMELAB_DISK")]).encode()).hexdigest()
    h = "".join("0123456789abcdfghijklmnpqrsvwxyz"[int(c, 16)] for c in h[:32])
    out = os.path.join(store, f"{h}-{a}")
    os.makedirs(out, exist_ok=True)
    if a == "installer":
        os.makedirs(os.path.join(out, "iso"), exist_ok=True)
        open(os.path.join(out, "iso", "nixos-minimal-test.iso"), "w").write("iso")
    l = link if i == 0 else f"{link}-{i}"
    if os.path.lexists(l): os.unlink(l)
    os.symlink(out, l)
'''

FAKE_NIX_STORE = r'''#!/usr/bin/env python3
import sys
paths = sys.argv[3:]
for p in paths: print(p)
print("/nix/store/" + "s" * 32 + "-glibc")
'''

LSBLK = {"blockdevices": [
    {"name": "nvme0n1", "path": "/dev/nvme0n1", "size": 256060514304, "type": "disk", "tran": "nvme",
     "children": [{"name": "nvme0n1p2", "mountpoints": ["/", "/nix/store"]}]},
    {"name": "sdb", "path": "/dev/sdb", "size": 30765219840, "type": "disk", "tran": "usb", "rm": True,
     "vendor": "SanDisk ", "model": "Ultra Fit", "mountpoints": [None],
     "children": [{"name": "sdb1", "type": "part", "size": 30765219840, "mountpoints": ["/run/media/x/STICK"],
                   "label": "NIXOS-GRAPH", "fstype": "vfat", "fsused": 265289728}]},
    {"name": "sdc", "path": "/dev/sdc", "size": 1000204886016, "type": "disk", "tran": "usb",
     "model": "Backup", "children": [{"name": "sdc1", "type": "part", "mountpoints": ["[SWAP]"], "fstype": "swap"}]},
    {"name": "sdd", "path": "/dev/sdd", "size": 64 << 30, "type": "disk", "tran": "usb", "model": "Data",
     "children": [{"name": "sdd1", "type": "part", "size": 64 << 30, "mountpoints": ["/srv/data"], "fstype": "ext4"}]},
    {"name": "sde", "path": "/dev/sde", "size": 16 << 30, "type": "disk", "tran": "usb", "model": "Blank",
     "mountpoints": [None]},
    {"name": "sdf", "path": "/dev/sdf", "size": 16 << 30, "type": "disk", "tran": "usb", "model": "Locked",
     "children": [{"name": "sdf1", "type": "part", "fstype": "crypto_LUKS",
                   "children": [{"name": "luks", "type": "crypt", "mountpoints": [None]}]}]},
]}


def stick_hello(mac="52:54:00:12:34:56", disk="/dev/disk/by-id/ata-WDC_1", **kw):
    return {"stage": "stick", "mac": mac, "ip": "192.168.1.40", "cpu": "Intel", "ram": 8 << 30,
            "target": {"path": disk, "model": "WDC", "size": 500 << 30}, **kw}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nodes-test-"))
        bin_ = self.tmp / "bin"
        bin_.mkdir()
        for name, text in (("nix", FAKE_NIX), ("nix-store", FAKE_NIX_STORE)):
            (bin_ / name).write_text(text)
            (bin_ / name).chmod(0o755)
        (self.tmp / "store").mkdir()
        self.env = {"PATH": f"{bin_}:{os.environ['PATH']}", "FAKE_STORE": str(self.tmp / "store"),
                    "FAKE_LOG": str(self.tmp / "nix.log"), "FAKE_FAIL": ""}
        self.saved = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        self.sticks = U.sticks
        U.sticks = lambda lsblk_json=None: []  # never run the real lsblk
        self.app = self.make_app()

    def make_app(self, **kw):
        kw = {"state": self.tmp / "state", "flake": self.tmp / "flake", "nixpkgs": "",
              "master": "192.168.1.11:8080", "countdown": 60, "min_free": 0, "start_cache": False, **kw}
        return S.App(**kw)

    def tearDown(self):
        # A build still queued would run after the fakes are gone, against the real nix.
        self.drain()
        U.sticks = self.sticks
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def drain(self):
        self.app.builder.jobs.join()

    def builds(self):
        p = self.tmp / "nix.log"
        return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []

    def install_plan(self, **kw):
        self.assertEqual(self.app.hello(stick_hello(**kw))["action"], "wait")
        self.drain()
        r = self.app.hello(stick_hello(**kw))
        self.assertEqual(r["action"], "install", r)
        return r


class TestMachines(Base):
    def test_first_hello_builds_then_plans(self):
        r = self.app.hello(stick_hello())
        self.assertEqual(r["action"], "wait")
        self.assertIn("node1", r["message"])
        self.drain()
        b = self.builds()[-1]
        self.assertEqual(b["attrs"], ["follower", "follower-disko"])
        self.assertEqual(b["env"]["HOMELAB_NODE"], "node1")
        self.assertEqual(b["env"]["HOMELAB_DISK"], "/dev/disk/by-id/ata-WDC_1")
        self.assertEqual(b["env"]["HOMELAB_MASTER"], "192.168.1.11:8080")
        self.assertEqual(b["env"]["HOMELAB_CACHE_KEY"], "homelab-1:PUBLIC")
        r = self.app.hello(stick_hello())
        self.assertEqual(r["action"], "install")
        plan = r["plan"]
        self.assertEqual(plan["name"], "node1")
        self.assertTrue(plan["system"].endswith("-follower"))
        self.assertTrue(plan["disko"].endswith("-follower-disko"))
        self.assertEqual(plan["cache"], "http://192.168.1.11:8080/svc/nodes/cache")
        self.assertEqual(plan["countdown"], 60)
        self.assertEqual(self.app.node_list()[0]["state"], "countdown")
        # its roots keep the builds alive, and the cache may now serve them
        roots = sorted(p.name for p in (self.tmp / "state" / "roots").iterdir())
        self.assertEqual(roots, ["node1", "node1-1"])
        self.assertIn(Path(plan["system"]).name[:32], self.app.cache.allowed)
        # the registry survives a restart
        again = self.make_app()
        self.assertEqual(again.node_list()[0]["name"], "node1")

    def test_second_machine_gets_next_name(self):
        self.install_plan()
        r = self.app.hello(stick_hello(mac="52:54:00:00:00:02"))
        self.assertIn("node2", r["message"])

    def test_bad_input_refused(self):
        for bad in (stick_hello(mac="nope"), stick_hello(disk="/dev/sda; reboot"),
                    stick_hello(disk="sda"), stick_hello(disk="/dev/$(id)")):
            with self.assertRaises(ValueError):
                self.app.hello(bad)
        with self.assertRaises(ValueError):
            self.app.progress({"mac": "52:54:00:12:34:56", "step": "countdown"})  # unknown machine
        self.assertEqual(self.builds(), [])

    def test_cancel_during_countdown(self):
        self.install_plan()
        self.assertEqual(self.app.progress({"mac": "52:54:00:12:34:56", "step": "countdown"}),
                         {"cancel": False})
        self.app.cancel("node1")
        self.assertEqual(self.app.progress({"mac": "52:54:00:12:34:56", "step": "countdown"}),
                         {"cancel": True})
        self.assertEqual(self.app.node_list()[0]["state"], "cancelled")
        r = self.app.hello(stick_hello())
        self.assertEqual((r["action"], r["retry"]), ("hold", True))
        self.app.retry("node1")
        self.assertEqual(self.app.hello(stick_hello())["action"], "install")
        self.assertEqual(len(self.builds()), 1)  # the retry reused the build

    def test_cancel_at_the_machine(self):
        self.install_plan()
        self.app.progress({"mac": "52:54:00:12:34:56", "step": "cancelled", "message": "cancelled at the machine"})
        self.assertEqual(self.app.hello(stick_hello())["action"], "hold")

    def test_install_then_hold(self):
        self.install_plan()
        mac = "52:54:00:12:34:56"
        for step in ("partitioning", "copying", "installing"):
            self.app.progress({"mac": mac, "step": step, "done": 5, "total": 10})
            with self.assertRaises(S.Refused):
                self.app.cancel("node1")
            with self.assertRaises(S.Refused):
                self.app.forget("node1")
        self.app.progress({"mac": mac, "step": "rebooting"})
        n = self.app.node_list()[0]
        self.assertTrue(n["installed"])
        # the stick left in: it must not erase the follower again
        r = self.app.hello(stick_hello())
        self.assertEqual(r["action"], "hold")
        self.assertIn("already node1", r["message"])
        # the follower reports in
        self.app.hello({"stage": "follower", "mac": mac, "name": "node1", "ip": "192.168.1.40",
                        "system": "/nix/store/x", "data": {"size": 400 << 30, "free": 399 << 30}, "uptime": 30})
        n = self.app.node_list()[0]
        self.assertEqual((n["state"], n["data"]["free"]), ("online", 399 << 30))
        self.app.nodes[mac]["lastSeen"] -= S.OFFLINE_S + 1
        self.assertEqual(self.app.node_list()[0]["state"], "offline")

    def test_reboot_mid_install_does_not_erase_again(self):
        self.install_plan()
        self.app.progress({"mac": "52:54:00:12:34:56", "step": "copying"})
        r = self.app.hello(stick_hello())
        self.assertEqual(r["action"], "hold")
        self.assertEqual(self.app.node_list()[0]["state"], "failed")
        self.app.retry("node1")
        self.assertEqual(self.app.hello(stick_hello())["action"], "install")

    def test_build_failure_and_retry(self):
        os.environ["FAKE_FAIL"] = "follower-disko"
        self.app.hello(stick_hello())
        self.drain()
        n = self.app.node_list()[0]
        self.assertEqual(n["state"], "build-failed")
        self.assertIn("failed with exit code 1", n["error"])
        self.assertEqual(self.app.hello(stick_hello())["action"], "hold")
        os.environ["FAKE_FAIL"] = ""
        self.app.retry("node1")
        self.drain()
        self.assertEqual(self.app.hello(stick_hello())["action"], "install")

    def test_disk_change_rebuilds(self):
        self.install_plan()
        r = self.app.hello(stick_hello(disk="/dev/disk/by-id/nvme-Other_2"))
        self.assertEqual(r["action"], "wait")
        self.drain()
        r = self.app.hello(stick_hello(disk="/dev/disk/by-id/nvme-Other_2"))
        self.assertEqual(r["action"], "install")
        self.assertEqual(self.builds()[-1]["env"]["HOMELAB_DISK"], "/dev/disk/by-id/nvme-Other_2")

    def test_forget(self):
        self.install_plan()
        system = Path(self.app.nodes["52:54:00:12:34:56"]["system"]).name[:32]
        self.app.forget("node1")
        self.assertEqual(self.app.node_list(), [])
        self.assertEqual(list((self.tmp / "state" / "roots").iterdir()), [])
        self.assertNotIn(system, self.app.cache.allowed)
        with self.assertRaises(KeyError):
            self.app.forget("node1")
        # booting the stick again starts over, as a new machine
        self.assertEqual(self.app.hello(stick_hello())["action"], "wait")

    def test_unknown_follower_registers(self):
        self.app.hello({"stage": "follower", "mac": "52:54:00:00:00:09", "name": "node7",
                        "data": {"size": 1, "free": 1}})
        self.assertEqual(self.app.node_list()[0]["name"], "node7")
        with self.assertRaises(ValueError):
            self.app.hello({"stage": "follower", "mac": "52:54:00:00:00:0a", "name": "rm -rf"})


class TestImage(Base):
    def test_build_image(self):
        self.app.build_image()
        self.drain()
        info = self.app.image_info()
        self.assertEqual(info["state"], "idle", list(self.app.image_log))
        self.assertTrue(info["image"]["iso"].endswith("/iso/nixos-minimal-test.iso"))
        self.assertEqual(info["image"]["master"], "192.168.1.11:8080")
        self.assertEqual(info["stale"], "")
        self.assertEqual([b["attrs"] for b in self.builds()], [["installer"], ["follower"]])
        self.assertTrue(all(not b["override"] for b in self.builds()))
        # the box moved to another address: the stick would look in the wrong place
        moved = self.make_app(master="192.168.1.50:8080")
        self.assertIn("192.168.1.50", moved.image_info()["stale"])

    def test_image_file(self):
        with self.assertRaises(KeyError):
            self.app.image_file()
        self.app.build_image()
        self.drain()
        self.assertTrue(self.app.image_file().endswith("/iso/nixos-minimal-test.iso"))
        # only the .iso the image's GC root holds, whatever image.json says
        other = self.tmp / "other.iso"
        other.write_bytes(b"x")
        self.app.image["iso"] = str(other)
        with self.assertRaises(KeyError):
            self.app.image_file()

    def test_nixpkgs_override(self):
        app = self.make_app(nixpkgs="flake:nixpkgs")
        app.build_image()
        app.builder.jobs.join()
        self.assertTrue(all(b["override"] for b in self.builds()))

    def test_refused_when_disk_is_full(self):
        app = self.make_app(min_free=1 << 60)
        with self.assertRaises(S.Refused) as e:
            app.build_image()
        self.assertIn("free", str(e.exception))
        self.assertEqual(self.builds(), [])

    def test_failure_is_reported(self):
        os.environ["FAKE_FAIL"] = "installer"
        self.app.build_image()
        self.drain()
        info = self.app.image_info()
        self.assertEqual(info["state"], "failed")
        self.assertIn("exit code 1", info["error"])


class TestCacheFilter(Base):
    def test_only_closures_of_roots(self):
        self.install_plan()
        c = self.app.cache
        system = Path(self.app.nodes["52:54:00:12:34:56"]["system"]).name[:32]
        dep = "s" * 32
        other = "a" * 32
        self.assertTrue(c.allowed_request("/nix-cache-info", ""))
        self.assertTrue(c.allowed_request(f"/{system}.narinfo", ""))
        self.assertTrue(c.allowed_request(f"/{dep}.narinfo", ""))
        self.assertFalse(c.allowed_request(f"/{other}.narinfo", ""))
        self.assertTrue(c.allowed_request("/nar/0jyx.nar", f"hash={system}"))
        self.assertFalse(c.allowed_request("/nar/0jyx.nar", f"hash={other}"))
        self.assertFalse(c.allowed_request("/nar/0jyx.nar", ""))
        self.assertFalse(c.allowed_request(f"/{system}.ls", ""))
        self.assertFalse(c.allowed_request(f"/log/{system}-x.drv", ""))


class TestWifi(Base):
    PSK = "N0t$the@real!one"

    def test_kept_private(self):
        self.assertEqual(self.app.set_wifi({"ssid": "Home Net", "psk": self.PSK}), {"ssid": "Home Net"})
        f = self.app.state / "wifi.json"
        self.assertEqual(f.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(f.read_text()), {"ssid": "Home Net", "psk": self.PSK})
        self.assertNotIn(self.PSK, json.dumps(self.app.status()))
        self.assertEqual(self.app.status()["wifi"], {"ssid": "Home Net"})
        self.app.set_wifi({"ssid": ""})
        self.assertEqual(json.loads(f.read_text()), {"ssid": "", "psk": ""})

    def test_refused(self):
        for ssid, psk in [("Home", "short"), ("Home", "x" * 64), ("Home", "pass\u00e9word"), ("Home", " leading space"),
                          ("x" * 33, self.PSK), ('say "hi"', self.PSK), ("a;b", self.PSK), (" Home", self.PSK), ("a\nb", self.PSK)]:
            with self.assertRaises(ValueError, msg=(ssid, psk)):
                self.app.set_wifi({"ssid": ssid, "psk": psk})
        self.assertFalse((self.app.state / "wifi.json").exists())
        # a curly apostrophe, and a raw 64-hex key, are fine
        self.assertEqual(self.app.set_wifi({"ssid": "Zineb\u2019s iPhone", "psk": "a" * 64})["ssid"], "Zineb\u2019s iPhone")

    def test_only_the_stick_gets_the_password(self):
        self.app.set_wifi({"ssid": "Home Net", "psk": self.PSK})
        self.app.build_image()
        self.drain()
        self.install_plan()
        by = {tuple(b["attrs"]): b["env"] for b in self.builds()}
        self.assertEqual(by[("installer",)]["HOMELAB_WIFI_PSK"], self.PSK)
        for attrs in (("follower",), ("follower", "follower-disko")):
            self.assertEqual(by[attrs]["HOMELAB_WIFI_SSID"], "Home Net")
            self.assertNotIn("HOMELAB_WIFI_PSK", by[attrs])
        img = json.loads((self.app.state / "image.json").read_text())
        self.assertEqual(img["wifi"], "Home Net")
        self.assertNotIn(self.PSK, json.dumps(img))
        self.assertIn("joins the Wi-Fi", "\n".join(self.app.image_log))

    def test_no_wifi_no_env(self):
        self.app.build_image()
        self.drain()
        self.assertTrue(all("HOMELAB_WIFI_SSID" not in b["env"] and "HOMELAB_WIFI_PSK" not in b["env"]
                            for b in self.builds()))

    def test_image_goes_stale(self):
        self.app.build_image()
        self.drain()
        self.assertEqual(self.app.image_info()["stale"], "")
        self.app.set_wifi({"ssid": "Home Net", "psk": self.PSK})
        self.assertIn('doesn\'t know the Wi-Fi "Home Net"', self.app.image_info()["stale"])
        self.app.build_image()
        self.drain()
        self.assertEqual(self.app.image_info()["stale"], "")
        self.app.set_wifi({"ssid": "Home Net", "psk": "an0ther$pass"})
        self.assertIn("the Wi-Fi changed", self.app.image_info()["stale"])
        self.app.set_wifi({"ssid": ""})
        self.assertIn("which was removed", self.app.image_info()["stale"])

    def test_http(self):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        url = f"http://127.0.0.1:{httpd.server_address[1]}/api/wifi"

        def post(body):
            req = urllib.request.Request(url, method="POST", data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())
        self.assertEqual(post({"ssid": "Home Net", "psk": self.PSK}), (200, {"ssid": "Home Net"}))
        code, r = post({"ssid": "Home Net", "psk": "short"})
        self.assertEqual(code, 400)
        self.assertIn("8 to 63", r["error"])


class TestSticks(unittest.TestCase):
    def test_usb_disks_only(self):
        got = {s["path"]: s for s in U.sticks(json.dumps(LSBLK))}
        self.assertEqual(list(got), ["/dev/sdb", "/dev/sdc", "/dev/sdd", "/dev/sde", "/dev/sdf"])
        stick = got["/dev/sdb"]
        self.assertEqual(stick["model"], "SanDisk Ultra Fit")
        self.assertEqual(stick["mounted"], ["/run/media/x/STICK"])
        self.assertFalse(stick["system"])
        self.assertTrue(got["/dev/sdc"]["system"])  # holds swap

    def test_what_a_stick_holds(self):
        got = {s["path"]: s for s in U.sticks(json.dumps(LSBLK))}
        self.assertEqual(got["/dev/sdb"]["holds"], [{"label": "NIXOS-GRAPH", "fstype": "vfat",
                                                     "size": 30765219840, "used": 265289728}])
        self.assertEqual(got["/dev/sde"]["holds"], [])

    def test_which_can_be_written(self):
        """The desktop's automount doesn't stop a write (the NixOS unit unmounts it);
        a mount anywhere else, or encryption, does."""
        got = {s["path"]: s for s in U.sticks(json.dumps(LSBLK))}
        self.assertEqual(got["/dev/sdb"]["blocked"], "")
        self.assertEqual(got["/dev/sde"]["blocked"], "")
        self.assertIn("/srv/data", got["/dev/sdd"]["blocked"])
        self.assertIn("[SWAP]", got["/dev/sdc"]["blocked"])
        self.assertIn("crypt", got["/dev/sdf"]["blocked"])


class TestHTTP(Base):
    def setUp(self):
        super().setUp()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def tearDown(self):
        self.httpd.shutdown()
        super().tearDown()

    def call(self, method, path, body=None):
        req = urllib.request.Request(self.base + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            raw = e.read()
            return e.code, json.loads(raw) if raw else None

    def test_download_the_iso(self):
        code, r = self.call("GET", "/api/image/iso")
        self.assertEqual(code, 404)
        self.app.build_image()
        self.drain()
        with urllib.request.urlopen(self.base + "/api/image/iso", timeout=10) as resp:
            body = resp.read()
            self.assertEqual(resp.headers["Content-Type"], "application/octet-stream")
            self.assertIn('filename="homelab-follower-nixos-minimal-test.iso"', resp.headers["Content-Disposition"])
        self.assertEqual(body, Path(self.app.image_file()).read_bytes())
        head = urllib.request.Request(self.base + "/api/image/iso", method="HEAD")
        with urllib.request.urlopen(head, timeout=10) as resp:
            self.assertEqual(int(resp.headers["Content-Length"]), len(body))
            self.assertEqual(resp.read(), b"")

    def test_flow(self):
        code, r = self.call("POST", "/api/hello", stick_hello())
        self.assertEqual((code, r["action"]), (200, "wait"))
        self.drain()
        code, r = self.call("POST", "/api/hello", stick_hello())
        self.assertEqual(r["action"], "install")
        code, r = self.call("POST", "/api/nodes/node1/cancel")
        self.assertEqual(code, 200)
        code, r = self.call("POST", "/api/progress", {"mac": "52:54:00:12:34:56", "step": "countdown"})
        self.assertEqual(r, {"cancel": True})
        code, st = self.call("GET", "/api/status")
        self.assertEqual(st["nodes"][0]["state"], "cancelled")
        self.assertEqual(st["master"], "192.168.1.11:8080")
        code, r = self.call("POST", "/api/nodes/node9/retry")
        self.assertEqual(code, 404)
        code, r = self.call("POST", "/api/hello", {"stage": "stick", "mac": "bad"})
        self.assertEqual(code, 400)
        code, r = self.call("DELETE", "/api/nodes/node1")
        self.assertEqual(code, 200)

    def test_cache_refuses_unknown_paths(self):
        req = urllib.request.Request(self.base + "/cache/" + "a" * 32 + ".narinfo")
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(e.exception.code, 404)


class TestFollowerDownloads(Base):
    """Downloads on a follower: the page fills its inbox, the follower's check-in
    (nodes/mission.nix) reports its queue, takes the inbox and empties it."""
    MAC = "52:54:00:00:00:21"
    GAME = {"id": "Abc123_xyz", "title": "Some Game", "state": "downloading", "completed": 5 << 30,
            "total": 20 << 30, "speed": 3 << 20, "folder": "FitFast/Some Game", "parts": 12,
            "counts": {"done": 3, "error": 1}, "extra": "dropped"}

    def follower(self, name="node1"):
        self.app.hello({"stage": "follower", "mac": self.MAC, "name": name, "ip": "192.168.1.6",
                        "system": "/nix/store/x", "data": {"size": 200 << 30, "free": 199 << 30}})

    def report(self, **kw):
        return self.app.mission_report("node1", {"commit": "abc1234", "running": True, "downloads": [], **kw})

    def test_only_a_follower_with_a_bundle_takes_downloads(self):
        with self.assertRaises(KeyError):
            self.app.node_download("node1", {"text": "https://x/a.rar"})
        self.follower()
        with self.assertRaises(S.Refused):  # installed, but no mission report yet
            self.app.node_download("node1", {"text": "https://x/a.rar"})
        self.assertEqual(self.report(), {"inbox": []})
        with self.assertRaises(ValueError):
            self.app.node_download("node1", {"text": "  "})
        with self.assertRaises(ValueError):
            self.app.node_action("node1", {"game": "../etc", "act": "remove"})
        with self.assertRaises(ValueError):
            self.app.node_action("node1", {"game": "Abc123_xyz", "act": "shutdown"})

    def test_inbox_round_trip(self):
        self.follower()
        self.report()
        d = self.app.node_download("node1", {"text": "Some Game\nhttps://fuckingfast.co/a#x.part1.rar\n",
                                             "extract": True, "delete_archives": True})
        a = self.app.node_action("node1", {"game": "Abc123_xyz", "act": "pause"})
        n = self.app.node_list()[0]
        self.assertEqual([it["kind"] for it in n["inbox"]], ["download", "action"])
        self.assertEqual((n["inbox"][0]["label"], n["inbox"][0]["links"]), ("Some Game", 1))
        self.assertNotIn("text", n["inbox"][0])  # the page lists it; the follower gets the links
        r = self.report(downloads=[self.GAME])
        self.assertEqual([it["id"] for it in r["inbox"]], [d["id"], a["id"]])
        self.assertEqual(r["inbox"][0]["text"], "Some Game\nhttps://fuckingfast.co/a#x.part1.rar")
        self.assertIs(r["inbox"][0]["delete_archives"], True)
        g = self.app.node_list()[0]["mission"]["downloads"][0]
        self.assertEqual((g["title"], g["total"], g["counts"]["error"]), ("Some Game", 20 << 30, 1))
        self.assertNotIn("extra", g)
        # it took the download; the action failed on its side
        r = self.report(taken=[d["id"], "not-an-id"], failed=[{"id": a["id"], "error": "no such download"}])
        self.assertEqual(r, {"inbox": []})
        log = "\n".join(self.app.node_list()[0]["log"])
        self.assertIn("took the download: Some Game", log)
        self.assertIn("couldn't pause Abc123_xyz: no such download", log)
        # state survives a restart of the service
        self.app = self.make_app()
        self.assertEqual(self.app.node_list()[0]["mission"]["commit"], "abc1234")

    def test_take_back_and_limits(self):
        self.follower()
        self.report()
        d = self.app.node_download("node1", {"text": "https://x/a.rar"})
        self.app.inbox_drop("node1", d["id"])
        with self.assertRaises(S.Refused):
            self.app.inbox_drop("node1", d["id"])
        for _ in range(S.INBOX_MAX):
            self.app.node_action("node1", {"game": "Abc123_xyz", "act": "resume"})
        with self.assertRaises(S.Refused):
            self.app.node_action("node1", {"game": "Abc123_xyz", "act": "resume"})

    def test_http(self):
        self.follower()
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        base = f"http://127.0.0.1:{httpd.server_address[1]}"

        def call(method, path, body=None):
            req = urllib.request.Request(base + path, method=method, data=json.dumps(body or {}).encode(),
                                         headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())
        self.assertEqual(call("POST", "/api/nodes/node1/downloads", {"text": "https://x/a.rar"})[0], 409)
        self.assertEqual(call("POST", "/api/nodes/node1/mission", {"commit": "abc1234"}), (200, {"inbox": []}))
        code, d = call("POST", "/api/nodes/node1/downloads", {"text": "https://x/a.rar"})
        self.assertEqual(code, 200)
        code, r = call("POST", "/api/nodes/node1/actions", {"game": "Abc123_xyz", "act": "remove"})
        self.assertEqual(code, 200)
        self.assertEqual(call("DELETE", f"/api/nodes/node1/inbox/{r['id']}")[0], 200)
        code, r = call("POST", "/api/nodes/node1/mission", {"commit": "abc1234", "taken": [d["id"]]})
        self.assertEqual((code, r), (200, {"inbox": []}))
        self.assertEqual(call("POST", "/api/nodes/node9/mission", {})[0], 404)
        self.assertEqual(call("DELETE", "/api/nodes/node1/inbox/zz")[0], 404)


class TestCopies(Base):
    """Copies onto a follower: the agent (nodes/tools/copy-agent.py) reports, the page steers."""
    def report(self, cid="gta6", **kw):
        body = {"title": "GTA VI onto node1", "src": "/mnt/c/Games/GTA/", "dest": "node1:/srv/share/Games/GTA/",
                "host": "pc", "state": "copying", "done": 5 << 30, "total": 200 << 30, "files": 120,
                "filesDone": 20, "speed": 20 << 20, "file": "game/audio.rpf", "error": "",
                "wish": {"paused": False, "limit": 20}, "applied": {"paused": False, "limit": 20},
                "log": ["17:00:00 rsync started (20 MB/s)"], **kw}
        return self.app.copy_report(cid, body)

    def test_report_and_control(self):
        self.assertEqual(self.report(), {"want": {"paused": False, "limit": 20.0}})
        # the agent's wish counts only when the copy is new
        self.assertEqual(self.report(wish={"paused": True, "limit": 5}), {"want": {"paused": False, "limit": 20.0}})
        v = self.app.copy_control("gta6", {"paused": True})
        self.assertEqual(v["want"], {"paused": True, "limit": 20.0})
        self.app.copy_control("gta6", {"limit": "7.25"})
        self.assertEqual(self.report()["want"], {"paused": True, "limit": 7.2})
        c = self.app.status()["copies"][0]
        self.assertEqual((c["id"], c["done"], c["filesDone"], c["file"], c["away"]),
                         ("gta6", 5 << 30, 20, "game/audio.rpf", False))
        self.assertEqual(c["applied"], {"paused": False, "limit": 20.0})
        for bad in ({"limit": -1}, {"limit": "fast"}, {"limit": S.LIMIT_MAX + 1}):
            with self.assertRaises(ValueError):
                self.app.copy_control("gta6", bad)
        with self.assertRaises(S.NoCopy):
            self.app.copy_control("other", {"paused": True})
        with self.assertRaises(ValueError):
            self.report(state="exploded")
        with self.assertRaises(ValueError):
            self.report(cid="../x")
        # survives a restart of the service
        self.app = self.make_app()
        self.assertEqual(self.app.copy_list()[0]["want"], {"paused": True, "limit": 7.2})

    def test_forget_and_end(self):
        self.report()
        with self.assertRaises(S.Refused):  # its agent is still at it
            self.app.copy_forget("gta6")
        self.app.copies["gta6"]["at"] -= S.COPY_AWAY_S + 1
        self.assertTrue(self.app.copy_list()[0]["away"])
        self.app.copy_forget("gta6")
        self.assertEqual(self.app.copy_list(), [])
        self.report(state="done", done=200 << 30)
        self.assertTrue(self.app.copy_list()[0]["finished"])
        with self.assertRaises(S.Refused):
            self.app.copy_control("gta6", {"paused": True})
        self.app.copy_forget("gta6")
        for i in range(S.COPIES_MAX):
            self.report(cid=f"c{i}")
        with self.assertRaises(S.Refused):
            self.report(cid="one-too-many")

    def test_http(self):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        base = f"http://127.0.0.1:{httpd.server_address[1]}"

        def call(method, path, body=None):
            req = urllib.request.Request(base + path, method=method, data=json.dumps(body or {}).encode(),
                                         headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())
        self.assertEqual(call("POST", "/api/copies/gta6/control", {"paused": True})[0], 404)
        code, r = call("POST", "/api/copies/gta6/report", {"state": "copying", "wish": {"limit": 10}})
        self.assertEqual((code, r), (200, {"want": {"paused": False, "limit": 10.0}}))
        code, r = call("POST", "/api/copies/gta6/control", {"paused": True, "limit": 0})
        self.assertEqual((code, r["want"]), (200, {"paused": True, "limit": 0.0}))
        self.assertEqual(call("POST", "/api/copies/gta6/report", {"state": "nope"})[0], 400)
        self.assertEqual(call("DELETE", "/api/copies/gta6")[0], 409)
        self.assertEqual(call("POST", "/api/copies/gta6/report", {"state": "done"})[0], 200)
        self.assertEqual(call("DELETE", "/api/copies/gta6"), (200, {"ok": True}))
        self.assertEqual(call("POST", "/api/copies/Bad.Id/report", {"state": "copying"})[0], 404)


class TestPhones(Base):
    """Phones lend storage (phone/): they check in, the page re-pairs and forgets them."""
    ID = "0123456789abcdef0123456789abcdef"

    def hello(self, token=None, pid=None, **kw):
        body = {"id": pid or self.ID, "model": "samsung SM-A725F", "android": "14", "app": "1.0",
                "ip": "192.168.1.50", "port": 8800, "battery": 80, "charging": True,
                "volumes": [{"name": "internal", "free": 40 << 30, "total": 110 << 30, "reserve": 10 << 30},
                            {"name": "sd", "free": 200 << 30, "total": 238 << 30, "reserve": 1 << 30}], **kw}
        return self.app.phone_hello(body, f"Bearer {token}" if token else "")

    def test_token_once(self):
        r = self.hello()
        self.assertEqual(r["name"], "phone1")
        tok = r["token"]
        self.assertGreaterEqual(len(tok), 40)
        self.assertNotIn("token", self.hello(token=tok))
        for bad in (None, "wrong", tok + "x"):
            with self.assertRaises(S.Refused):
                self.hello(token=bad)
        st = self.app.status()
        self.assertNotIn(tok, json.dumps(st))
        p = st["phones"][0]
        self.assertEqual((p["name"], p["state"], p["battery"], p["charging"], p["ip"], p["port"]),
                         ("phone1", "online", 80, True, "192.168.1.50", 8800))
        self.assertEqual(p["volumes"][1], {"name": "sd", "free": 200 << 30, "total": 238 << 30, "reserve": 1 << 30})
        f = self.tmp / "state" / "phones.json"
        self.assertEqual(f.stat().st_mode & 0o777, 0o600)
        self.assertIn(tok, f.read_text())  # kept for mounting the phone later
        self.app = self.make_app()  # survives a restart
        self.assertNotIn("token", self.hello(token=tok))
        self.assertEqual(self.hello(pid="f" * 32)["name"], "phone2")

    def test_repair(self):
        tok = self.hello()["token"]
        self.assertTrue(self.app.phone_repair("phone1")["repair"])
        new = self.hello()["token"]  # the phone dropped its token and asked again
        self.assertNotEqual(new, tok)
        with self.assertRaises(S.Refused):
            self.hello(token=tok)  # the old one is dead
        with self.assertRaises(S.Refused):
            self.hello()  # and Re-pair gave one new token only
        self.assertNotIn("token", self.hello(token=new))
        self.assertFalse(self.app.phone_list()[0]["repair"])
        with self.assertRaises(KeyError):
            self.app.phone_repair("phone9")

    def test_offline(self):
        self.hello()
        self.app.phones[self.ID]["lastSeen"] -= S.PHONE_OFFLINE_S + 1
        self.assertEqual(self.app.phone_list()[0]["state"], "offline")

    def test_cleaning_and_caps(self):
        self.hello(model="x" * 500, battery=150, charging="yes",
                   volumes=[{"name": f"v{i}", "free": -5, "total": "lots"} for i in range(10)] + ["junk"])
        p = self.app.phone_list()[0]
        self.assertEqual((len(p["model"]), p["battery"], p["charging"]), (100, None, False))
        self.assertEqual(len(p["volumes"]), S.PHONE_VOLUMES_MAX)
        self.assertEqual(p["volumes"][0], {"name": "v0", "free": 0, "total": 0, "reserve": 0})
        for bad in ({"ip": "8.8.8.8"}, {"ip": "100.64.0.1"}, {"ip": "127.0.0.1"}, {"ip": "nope"}, {"port": 80},
                    {"port": "8800"}, {"port": 70000}, {"pid": "../x"}, {"pid": "short"}):
            with self.assertRaises(ValueError):
                self.hello(**bad) if "pid" not in bad else self.hello(pid=bad["pid"])
        self.assertEqual(len(self.app.phone_list()), 1)
        for i in range(1, S.PHONES_MAX):
            self.hello(pid=f"{i:032x}")
        with self.assertRaises(S.Refused):
            self.hello(pid="e" * 32)
        self.app.phone_forget("phone1")
        self.assertEqual(len(self.app.phone_list()), S.PHONES_MAX - 1)
        self.assertIn("token", self.hello(pid="e" * 32))  # room again

    def test_http(self):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        base = f"http://127.0.0.1:{httpd.server_address[1]}"

        def call(method, path, body=None, auth=None):
            h = {"Content-Type": "application/json", **({"Authorization": auth} if auth else {})}
            req = urllib.request.Request(base + path, method=method, data=json.dumps(body or {}).encode(), headers=h)
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())
        body = {"id": self.ID, "ip": "192.168.1.50", "port": 8800, "volumes": []}
        code, r = call("POST", "/api/phone/hello", body)
        self.assertEqual((code, r["name"]), (200, "phone1"))
        tok = r["token"]
        self.assertEqual(call("POST", "/api/phone/hello", body)[0], 409)
        self.assertEqual(call("POST", "/api/phone/hello", body, "Bearer " + tok), (200, {"name": "phone1", "interval": 60}))
        self.assertEqual(call("POST", "/api/phone/hello", {**body, "ip": "8.8.8.8"}, "Bearer " + tok)[0], 400)
        self.assertEqual(call("POST", "/api/phones/phone1/repair")[0], 200)
        self.assertIn("token", call("POST", "/api/phone/hello", body)[1])
        self.assertNotIn("token", json.dumps(call("GET", "/api/status")[1]["phones"]))
        self.assertEqual(call("DELETE", "/api/phones/phone1"), (200, {"ok": True}))
        self.assertEqual(call("DELETE", "/api/phones/phone1")[0], 404)


def fake_phone(root: Path, token: str):
    """A phone's WebDAV as phone/.../Dav.kt answers it: Bearer token, PROPFIND Depth 1 (same XML), GET with one Range."""
    import email.utils
    import urllib.parse
    from http.server import BaseHTTPRequestHandler

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body=b"", headers=()):
            self.send_response(code)
            for k, v in headers:
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _target(self):
            if self.headers.get("Authorization") != "Bearer " + token:
                self._send(401, b"unauthorized\n")
                return None
            segs = [urllib.parse.unquote(s) for s in self.path.split("?")[0].split("/") if s]
            f = root.joinpath(*segs) if segs else root
            if not f.exists():
                self._send(404, b"not found\n")
                return None
            return segs, f

        def do_PROPFIND(self):  # noqa: N802
            t = self._target()
            if not t:
                return
            segs, f = t

            def entry(segs, f):
                href = "/" + "/".join(urllib.parse.quote(s, safe="") for s in segs) + ("/" if f.is_dir() and segs else "")
                date = email.utils.formatdate(f.stat().st_mtime, usegmt=True)
                kind = "<D:resourcetype><D:collection/></D:resourcetype>" if f.is_dir() else \
                    f"<D:resourcetype/><D:getcontentlength>{f.stat().st_size}</D:getcontentlength>"
                return (f"<D:response><D:href>{href}</D:href><D:propstat><D:prop><D:displayname>{f.name}</D:displayname>"
                        f"{kind}<D:getlastmodified>{date}</D:getlastmodified></D:prop>"
                        "<D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>\n")
            xml = '<?xml version="1.0" encoding="utf-8"?>\n<D:multistatus xmlns:D="DAV:">\n' + entry(segs, f)
            if f.is_dir():
                xml += "".join(entry(segs + [c.name], c) for c in sorted(f.iterdir()))
            self._send(207, (xml + "</D:multistatus>\n").encode(), [("Content-Type", "application/xml; charset=utf-8")])

        def do_GET(self):  # noqa: N802
            t = self._target()
            if not t:
                return
            data = t[1].read_bytes()
            rng = self.headers.get("Range")
            if rng:
                a, b = rng[6:].split("-")
                a, b = int(a), int(b) if b else len(data) - 1
                return self._send(206, data[a:b + 1], [("Content-Range", f"bytes {a}-{b}/{len(data)}"), ("Accept-Ranges", "bytes")])
            self._send(200, data, [("Accept-Ranges", "bytes")])

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


class TestPhoneFiles(TestHTTP):
    """The page reads a phone's files through the service (phonefs): listing, one file, a folder as a zip."""

    def setUp(self):
        super().setUp()
        r = self.app.phone_hello({"id": TestPhones.ID, "ip": "192.168.1.50", "port": 8800, "volumes": []})
        self.root = self.tmp / "phone"
        (self.root / "internal").mkdir(parents=True)
        (self.root / "shared" / "Test" / "sub dir").mkdir(parents=True)
        self.photo = bytes(range(256)) * 400
        (self.root / "shared" / "Test" / "a b é.jpg").write_bytes(self.photo)
        (self.root / "shared" / "Test" / "sub dir" / "n.txt").write_text("hello")
        (self.tmp / "secret.txt").write_text("not on the phone")
        self.phone = fake_phone(self.root, r["token"])
        self.addCleanup(self.phone.shutdown)
        p = self.app.phones[TestPhones.ID]
        p.update(ip="127.0.0.1", port=self.phone.server_address[1])

    def raw(self, path, headers=None):
        req = urllib.request.Request(self.base + path, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def test_listing(self):
        code, r = self.call("GET", "/api/phones/phone1/ls/")
        self.assertEqual(code, 200)
        self.assertEqual([(e["name"], e["dir"]) for e in r["entries"]], [("internal", True), ("shared", True)])
        code, r = self.call("GET", "/api/phones/phone1/ls/shared/Test")
        self.assertEqual((code, r["path"]), (200, "/shared/Test"))
        self.assertEqual([(e["name"], e["dir"], e["size"]) for e in r["entries"]],
                         [("sub dir", True, 0), ("a b é.jpg", False, len(self.photo))])
        self.assertIsInstance(r["entries"][1]["mtime"], float)
        self.assertEqual(self.call("GET", "/api/phones/phone1/ls/shared/nope")[0], 404)

    def test_file_and_range(self):
        path = "/api/phones/phone1/file/shared/Test/" + urllib.parse.quote("a b é.jpg")
        code, h, body = self.raw(path)
        self.assertEqual((code, body), (200, self.photo))
        self.assertIn("filename*=UTF-8''a%20b%20%C3%A9.jpg", h["Content-Disposition"])
        code, h, body = self.raw(path, {"Range": "bytes=1000-1999"})
        self.assertEqual((code, body, h["Content-Range"]), (206, self.photo[1000:2000], f"bytes 1000-1999/{len(self.photo)}"))

    def test_zip(self):
        import io
        import zipfile
        code, h, body = self.raw("/api/phones/phone1/zip/shared/Test")
        self.assertEqual((code, h["Content-Type"]), (200, "application/zip"))
        self.assertIn('filename="Test.zip"', h["Content-Disposition"])
        z = zipfile.ZipFile(io.BytesIO(body))
        self.assertEqual(sorted(z.namelist()), ["a b é.jpg", "sub dir/n.txt"])
        self.assertEqual(z.read("a b é.jpg"), self.photo)
        self.assertEqual(z.read("sub dir/n.txt"), b"hello")
        self.assertIsNone(z.testzip())
        self.assertEqual(self.raw("/api/phones/phone1/zip/shared/nope")[0], 404)

    def test_refused(self):
        for p in ("/api/phones/phone1/file/shared/%2e%2e/%2e%2e/secret.txt", "/api/phones/phone1/ls/shared/..",
                  "/api/phones/phone1/file/shared/a%2fb", "/api/phones/phone1/file/x%5cy", "/api/phones/phone1/file/%ff"):
            code, _, body = self.raw(p)
            self.assertEqual(code, 400, p)
            self.assertNotIn(b"not on the phone", body)
        self.assertEqual(self.raw("/api/phones/phone1/file/")[0], 400)  # the top level isn't a file
        self.assertEqual(self.raw("/api/phones/phone9/ls/")[0], 404)
        self.app.phones[TestPhones.ID]["token"] = "stale"  # the phone was re-paired elsewhere: it refuses
        code, r = self.call("GET", "/api/phones/phone1/ls/")
        self.assertEqual(code, 502)
        self.assertNotIn("stale", json.dumps(r))
        self.app.phones[TestPhones.ID]["lastSeen"] = time.time() - 3600
        code, r = self.call("GET", "/api/phones/phone1/ls/")
        self.assertEqual(code, 409)
        self.assertIn("offline", r["error"])


if __name__ == "__main__":
    unittest.main()
