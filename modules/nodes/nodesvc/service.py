"""The nodes service: the stick's image, the machines that booted it, and the
followers they became. State lives in <share>/.nodes (NODES_STATE):

  image.json       the last image built: its ISO, the master and cache key baked in
  nodes.json       machines by MAC address (names, install progress, last hello)
  roots/           GC roots of what was built; the cache serves their closures only
  cache-key.sec    the cache's signing key (0600), and .pub

A machine's life, as `state`:
  building -> ready -> countdown -> partitioning -> copying -> installing -> rebooting
  -> online (a follower said hello) / offline (no hello for OFFLINE_S)
  side exits: build-failed, cancelled, failed (Retry goes back to ready).
The stick asks with POST /api/hello and reports with POST /api/progress (install.sh).

Downloads on a follower (one with a mission bundle, nodes/mission.nix): the page
puts a download, or an action on one of the follower's downloads, in its `inbox`.
The follower checks in every 30 s (POST /api/nodes/<name>/mission) with its own
FitFast's queue and the inbox items it has taken; the reply is what's left in
its inbox. So the homelab never connects to a follower, and a follower that's
away carries on with its downloads and reports again once it's back.

Copies onto a follower (nodes/tools/copy-agent.py): the same idea for rsync
from another machine. Its agent reports every few seconds (POST
/api/copies/<id>/report) and gets back what the page wants: paused or not, and
the speed limit. State in copies.json.

Phones (phone/, the Android app): a phone lends its app's own folders over WebDAV.
It checks in every 60 s (POST /api/phone/hello) with its address, volumes and
battery. The first hello pairs it: the reply carries its token, once. Later hellos
must carry that token (Authorization: Bearer); Re-pair on the page lets the next
hello get a new one. Tokens live in phones.json (0600), for mounting the phone
later, and are never returned by the API.
"""
from __future__ import annotations

import collections
import glob
import hashlib
import hmac
import ipaddress
import logging
import os
import re
import secrets
import threading
import time
from pathlib import Path

from . import util as U
from .builds import Builder, BuildError
from .cache import Cache

log = logging.getLogger("nodes")

MAC = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")
DISK = re.compile(r"^/dev/[A-Za-z0-9/_.:+@-]{1,200}$")
NAME = re.compile(r"^node[0-9]{1,3}$")
MAX_NODES = 64
OFFLINE_S = 180
LOG_LINES = 60

INBOX_MAX = 50              # downloads and actions waiting for one follower
TEXT_MAX = 100_000          # links pasted for one download
GAMES_MAX = 200             # downloads a follower reports
GAME_ID = re.compile(r"^[A-Za-z0-9_-]{6,40}$")
ITEM_ID = re.compile(r"^[0-9a-f]{8}$")
ACTIONS = ("pause", "resume", "retry", "remove")

COPY_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
COPIES_MAX = 20
COPY_AWAY_S = 30            # the agent reports every 3 s
COPY_SAVE_S = 30            # progress alone is written to disk this often at most
COPY_STATES = ("starting", "copying", "paused", "waiting", "verifying", "done", "failed", "stopped")
COPY_ENDED = ("done", "failed")
LIMIT_MAX = 10_000          # MB/s (MiB, as the page shows them)

PHONE_ID = re.compile(r"^[0-9a-f]{16,64}$")
PHONE_NAME = re.compile(r"^phone[0-9]{1,3}$")
VOLUME = re.compile(r"^[a-z0-9_-]{1,20}$")
PHONES_MAX = 16
PHONE_VOLUMES_MAX = 4
PHONE_OFFLINE_S = 180       # it checks in every 60 s
LAN_NETS = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fe80::/10", "fc00::/7")]

STICK_STEPS = ("countdown", "cancelled", "partitioning", "copying", "installing", "rebooting", "failed")
ERASING = ("partitioning", "copying", "installing")


class Refused(Exception):
    """A request that can't be done now; the message says why."""


class NoCopy(LookupError):
    """No copy by that id."""


def _text(v, n: int = 300) -> str:
    return str(v if v is not None else "")[:n]


def _int(v) -> int:
    try:
        return max(0, int(v))
    except (TypeError, ValueError):
        return 0


class App:
    def __init__(self, state: Path = U.STATE, flake: Path = U.FLAKE, nixpkgs: str = U.NIXPKGS,
                 master: str = "", countdown: int = U.COUNTDOWN_S, min_free: int = U.MIN_FREE,
                 start_cache: bool = True) -> None:
        self.state, self.flake = Path(state), Path(flake)
        self.state.mkdir(parents=True, exist_ok=True)
        self._master = master
        self.countdown, self.min_free = countdown, min_free
        self.lock = threading.RLock()
        self.nodes: dict[str, dict] = U.read_json(self.state / "nodes.json", {})
        self.image: dict = U.read_json(self.state / "image.json", {})
        self.copies: dict[str, dict] = U.read_json(self.state / "copies.json", {})
        self.phones: dict[str, dict] = U.read_json(self.state / "phones.json", {})
        self._copies_saved = 0.0
        self.image_job = {"state": "idle", "error": "", "started": 0.0, "finished": 0.0}
        self.image_log: collections.deque[str] = collections.deque(maxlen=400)
        self.builder = Builder(self.state, self.flake, nixpkgs)
        self.cache = Cache(self.state, self.builder, start=start_cache)
        with self.lock:
            for n in self.nodes.values():  # a build cut short by a restart
                if n.get("state") == "building":
                    self._queue_node(n)

    def master(self) -> str:
        return self._master or U.master_address()

    def _save(self) -> None:
        U.write_json(self.state / "nodes.json", self.nodes)

    # ── the stick's image ────────────────────────────────────────────────────
    def build_image(self) -> None:
        with self.lock:
            if self.image_job["state"] == "building":
                raise Refused("the image is already being built")
            free = U.nix_free()
            if free < self.min_free:
                raise Refused(f"only {free >> 30} GB free for /nix/store; building needs "
                              f"{self.min_free >> 30} GB. Free some space first")
            self.image_job = {"state": "building", "error": "", "started": time.time(), "finished": 0.0}
            self.image_log.clear()
        self.builder.submit("the stick's image", self._image_job)

    def _image_job(self) -> None:
        say = self.image_log.append
        try:
            key = U.ensure_key(self.state)
            master = self.master()
            wifi = self._wifi()
            env = {"HOMELAB_MASTER": master, "HOMELAB_CACHE_KEY": key,
                   "HOMELAB_NODE": "node0", "HOMELAB_DISK": "/dev/sda", **self._wifi_env(wifi)}
            say(f"The stick finds the homelab at {master}.")
            say(f'Without a cable, it joins the Wi-Fi "{wifi["ssid"]}".' if wifi["ssid"]
                else "No Wi-Fi set: the stick needs a cable.")
            # Only the stick gets the password; followers get it from the stick (install.sh).
            stick_env = {**env, **({"HOMELAB_WIFI_PSK": wifi["psk"]} if wifi["ssid"] else {})}
            (iso_dir,) = self.builder.build(["installer"], self.builder.roots / "image", stick_env, say)
            isos = sorted(glob.glob(os.path.join(iso_dir, "iso", "*.iso")))
            if not isos:
                raise BuildError(f"no .iso in {iso_dir}")
            # A follower as a template: the packages every follower shares get here now,
            # so a machine's own build later takes seconds.
            say("Building a follower's system, so a machine's own build is quick.")
            self.builder.build(["follower"], self.builder.roots / "template", env, say)
            iso = os.path.realpath(isos[0])
            image = {"iso": iso, "name": os.path.basename(iso), "size": os.path.getsize(iso),
                     "built": time.time(), "master": master, "cacheKey": key,
                     "wifi": wifi["ssid"], "wifiKey": self._wifi_key(wifi)}
            U.write_json(self.state / "image.json", image)
            with self.lock:
                self.image = image
                self.image_job.update(state="idle", finished=time.time())
            say("Done.")
        except Exception as e:
            say(f"FAILED: {e}")
            with self.lock:
                self.image_job.update(state="failed", error=str(e), finished=time.time())
        self.cache.refresh()

    def image_info(self) -> dict:
        with self.lock:
            info = {**self.image_job, **({"image": dict(self.image)} if self.image.get("iso") else {})}
            if self.image.get("iso"):
                stale = []
                if not os.path.exists(self.image["iso"]):
                    stale.append("its file is gone")
                if self.image.get("master") != self.master():
                    stale.append(f"it looks for the homelab at {self.image.get('master')}, "
                                 f"which is now at {self.master()}")
                try:
                    if self.image.get("cacheKey") != U.ensure_key(self.state):
                        stale.append("the cache's key changed")
                except Exception:
                    pass
                wifi = self._wifi()
                if self.image.get("wifiKey", "") != self._wifi_key(wifi):
                    had = self.image.get("wifi", "")
                    stale.append(f'it doesn\'t know the Wi-Fi "{wifi["ssid"]}"' if not had
                                 else f'it still joins the Wi-Fi "{had}", which was removed' if not wifi["ssid"]
                                 else "the Wi-Fi changed")
                info["stale"] = "; ".join(stale)
            return info

    # ── Wi-Fi ────────────────────────────────────────────────────────────────
    # The network the stick joins when there's no cable, and the followers after it.
    # Kept in <state>/wifi.json (0600); the API only ever gives out its name.
    def _wifi(self) -> dict:
        w = U.read_json(self.state / "wifi.json", {})
        return {"ssid": str(w.get("ssid") or ""), "psk": str(w.get("psk") or "")}

    @staticmethod
    def _wifi_env(wifi: dict) -> dict:
        return {"HOMELAB_WIFI_SSID": wifi["ssid"]} if wifi["ssid"] else {}

    @staticmethod
    def _wifi_key(wifi: dict) -> str:
        """Tells whether the image was built for the Wi-Fi set now, without keeping the password."""
        if not wifi["ssid"]:
            return ""
        return hashlib.sha256(f"{wifi['ssid']}\0{wifi['psk']}".encode()).hexdigest()[:16]

    def wifi_info(self) -> dict:
        return {"ssid": self._wifi()["ssid"]}

    def set_wifi(self, body: dict) -> dict:
        ssid, psk = str(body.get("ssid") or ""), str(body.get("psk") or "")
        if ssid:
            U.check_wifi(ssid, psk)
        else:
            psk = ""
        with self.lock:
            U.write_json(self.state / "wifi.json", {"ssid": ssid, "psk": psk}, mode=0o600)
        log.info("Wi-Fi for the stick: %s", f'"{ssid}"' if ssid else "none")
        return self.wifi_info()

    def image_file(self) -> str:
        """The built .iso, to download and write on another computer. Only the one
        the image's GC root holds, so nothing else in the store is served."""
        with self.lock:
            iso = self.image.get("iso") or ""
        built = os.path.realpath(self.builder.roots / "image")
        real = os.path.realpath(iso) if iso else ""
        if not real.endswith(".iso") or not real.startswith(built + os.sep) or not os.path.isfile(real):
            raise KeyError("image: build it first")
        return real

    # ── machines ─────────────────────────────────────────────────────────────
    def _next_name(self) -> str:
        used = {n["name"] for n in self.nodes.values()}
        i = 1
        while f"node{i}" in used:
            i += 1
        return f"node{i}"

    def _by_name(self, name: str) -> tuple[str, dict]:
        for mac, n in self.nodes.items():
            if n["name"] == name:
                return mac, n
        raise KeyError(name)

    def _log(self, n: dict, line: str) -> None:
        n.setdefault("log", []).append(f"{time.strftime('%H:%M:%S')} {line}")
        del n["log"][:-LOG_LINES]

    def _queue_node(self, n: dict) -> None:
        n.update(state="building", error="")
        self.builder.submit(n["name"], lambda mac=n["mac"]: self._node_job(mac))

    def _node_job(self, mac: str) -> None:
        with self.lock:
            n = self.nodes.get(mac)
            if not n or n.get("state") != "building":
                return
            name, disk = n["name"], n["disk"]["path"]
        lines: collections.deque[str] = collections.deque(maxlen=20)
        try:
            env = {"HOMELAB_MASTER": self.master(), "HOMELAB_CACHE_KEY": U.ensure_key(self.state),
                   "HOMELAB_NODE": name, "HOMELAB_DISK": disk, **self._wifi_env(self._wifi())}
            system, disko = self.builder.build(["follower", "follower-disko"],
                                               self.builder.roots / name, env, lines.append)
            err = ""
        except Exception as e:
            system = disko = ""
            err = str(e)
        self.cache.refresh()
        with self.lock:
            n = self.nodes.get(mac)
            if not n or n.get("name") != name:  # forgotten meanwhile
                self.builder.drop(name)
                return
            if err:
                n.update(state="build-failed", error=err)
                for line in lines:
                    self._log(n, line)
                self._log(n, f"building its system failed: {err}")
            else:
                n.update(state="ready", system=system, disko=disko, builtDisk=disk, error="")
                self._log(n, "its system is built")
            self._save()

    def hello(self, body: dict) -> dict:
        mac = _text(body.get("mac")).lower()
        if not MAC.match(mac):
            raise ValueError("bad mac")
        now = time.time()
        with self.lock:
            n = self.nodes.get(mac)
            if body.get("stage") == "follower":
                return self._follower_hello(mac, n, body, now)
            disk = body.get("target") or {}
            if not DISK.match(_text(disk.get("path"))):
                raise ValueError("bad target disk")
            facts = {"ip": _text(body.get("ip"), 64), "cpu": _text(body.get("cpu"), 120),
                     "ram": _int(body.get("ram")), "lastSeen": now,
                     "disk": {"path": _text(disk["path"]), "model": _text(disk.get("model"), 80),
                              "size": _int(disk.get("size"))}}
            if n is None:
                if len(self.nodes) >= MAX_NODES:
                    raise Refused("too many machines; forget some on the page")
                n = {"mac": mac, "name": self._next_name(), "first": now, "installed": False, **facts}
                self.nodes[mac] = n
                self._log(n, f"booted the stick ({facts['ip']}); building its system")
                self._queue_node(n)
                self._save()
            else:
                n.update(facts)
            name, state = n["name"], n["state"]
            if n.get("installed"):
                return {"action": "hold", "retry": True,
                        "message": f"This machine is already {name}: nothing to do. Take the stick out "
                                   "and restart it. (Forget it on the homelab page to install it again.)"}
            if state in ("ready", "countdown") and n.get("builtDisk") != n["disk"]["path"]:
                self._log(n, f"its disk is now {n['disk']['path']}; building again")
                self._queue_node(n)
                self._save()
                state = n["state"]
            if state == "building":
                return {"action": "wait", "message": f"The homelab is preparing {name}'s system..."}
            if state == "build-failed":
                return {"action": "hold", "retry": True,
                        "message": f"Building {name}'s system failed on the homelab: see its page. "
                                   "Retry there."}
            if state == "cancelled":
                return {"action": "hold", "retry": True,
                        "message": f"{name}'s install was cancelled. Retry on the homelab page to install."}
            if state in ERASING or state in ("failed", "rebooting"):
                # It restarted mid-install, or after a failure: don't erase again unasked.
                if state != "failed":
                    n["state"] = "failed"
                    self._log(n, f"booted the stick again during {state}")
                    self._save()
                return {"action": "hold", "retry": True,
                        "message": f"{name}'s last install didn't finish. Retry on the homelab page to "
                                   "install again."}
            # ready (or countdown again after a cancel at the machine)
            if state != "countdown":
                n["state"] = "countdown"
                n["cancel"] = False
                self._log(n, "the stick has its plan; counting down")
                self._save()
            return {"action": "install", "message": f"This machine becomes {name}.",
                    "plan": {"name": name, "system": n["system"], "disko": n["disko"],
                             "cache": f"http://{self.master()}/svc/nodes/cache",
                             "countdown": self.countdown}}

    def _follower_hello(self, mac: str, n: dict | None, body: dict, now: float) -> dict:
        name = _text(body.get("name"), 16)
        if n is None:
            if not NAME.match(name) or len(self.nodes) >= MAX_NODES:
                raise ValueError("unknown follower")
            n = {"mac": mac, "name": name, "first": now}
            self.nodes[mac] = n
            self._log(n, "a follower this homelab didn't know said hello")
        data = body.get("data") or {}
        was = n.get("state")
        n.update(installed=True, state="online", lastSeen=now, ip=_text(body.get("ip"), 64),
                 uptime=_int(body.get("uptime")), running=_text(body.get("system")),
                 data={"size": _int(data.get("size")), "free": _int(data.get("free"))}, error="")
        if was != "online":
            self._log(n, "online")
        self._save()
        return {"ok": True}

    def progress(self, body: dict) -> dict:
        mac = _text(body.get("mac")).lower()
        step = _text(body.get("step"), 20)
        with self.lock:
            n = self.nodes.get(mac)
            if n is None or step not in STICK_STEPS:
                raise ValueError("unknown machine or step")
            if n.get("installed"):
                return {"cancel": True}
            n["lastSeen"] = time.time()
            n["done"], n["total"] = _int(body.get("done")), _int(body.get("total"))
            msg = _text(body.get("message"), 500)
            if step == "countdown" and n.get("cancel"):
                n.update(state="cancelled", cancel=False)
                self._log(n, "cancelled on the page during the countdown")
                self._save()
                return {"cancel": True}
            if step != n.get("state") or step == "failed":
                self._log(n, msg or step)
            n["state"], n["step"] = step, msg
            n["error"] = msg if step == "failed" else ""
            if step == "rebooting":
                n["installed"] = True
            self._save()
            return {"cancel": False}

    def cancel(self, name: str) -> None:
        with self.lock:
            _, n = self._by_name(name)
            state = n.get("state")
            if state == "countdown":
                n["cancel"] = True  # the stick asks every 5 s
                self._log(n, "cancel asked on the page")
            elif state in ("building", "ready", "build-failed", "failed"):
                n["state"] = "cancelled"
                self._log(n, "cancelled on the page")
            elif state in ERASING or state == "rebooting":
                raise Refused(f"too late: {name} is already {state}")
            else:
                raise Refused(f"{name} isn't installing")
            self._save()

    def retry(self, name: str) -> None:
        with self.lock:
            _, n = self._by_name(name)
            state = n.get("state")
            if n.get("installed") or state not in ("cancelled", "failed", "build-failed"):
                raise Refused(f"{name} has nothing to retry")
            if state == "build-failed" or not (n.get("system") and os.path.exists(n["system"])):
                self._queue_node(n)
            else:
                n.update(state="ready", error="", step="")
            self._log(n, "retry asked on the page")
            self._save()

    def forget(self, name: str) -> None:
        with self.lock:
            mac, n = self._by_name(name)
            if n.get("state") in ERASING:
                raise Refused(f"{name} is installing; wait for it to finish or fail")
            del self.nodes[mac]
            self.builder.drop(name)
            self._save()
        self.cache.refresh()

    # ── downloads on followers ───────────────────────────────────────────────
    def _mission_node(self, name: str) -> dict:
        _, n = self._by_name(name)
        if not n.get("installed") or not (n.get("mission") or {}).get("commit"):
            raise Refused(f"{name} can't download yet: it has no mission bundle "
                          "(it reports one once it's installed, see nodes/mission.nix)")
        return n

    def _inbox_add(self, n: dict, item: dict) -> dict:
        box = n.setdefault("inbox", [])
        if len(box) >= INBOX_MAX:
            raise Refused(f"{n['name']} already has {INBOX_MAX} things waiting for it")
        item = {"id": secrets.token_hex(4), "at": time.time(), **item}
        box.append(item)
        self._save()
        return item

    def node_download(self, name: str, body: dict) -> dict:
        """Queue links (as pasted on the page) for a follower's own FitFast."""
        text = str(body.get("text") or "").strip()
        if not text:
            raise ValueError("no links")
        if len(text) > TEXT_MAX:
            raise ValueError("too many links at once")
        with self.lock:
            n = self._mission_node(name)
            first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
            links = sum(1 for w in text.split() if "://" in w)
            item = self._inbox_add(n, {"kind": "download", "text": text, "label": first[:120], "links": links,
                                       "extract": body.get("extract") is not False,
                                       "delete_archives": body.get("delete_archives") is True,
                                       "reverse": body.get("reverse") is True})
            self._log(n, f"download sent: {item['label']}")
            self._save()
            return {"id": item["id"]}

    def node_action(self, name: str, body: dict) -> dict:
        game, act = str(body.get("game") or ""), str(body.get("act") or "")
        if not GAME_ID.match(game) or act not in ACTIONS:
            raise ValueError("bad game or action")
        with self.lock:
            n = self._mission_node(name)
            item = self._inbox_add(n, {"kind": "action", "game": game, "act": act})
            return {"id": item["id"]}

    def inbox_drop(self, name: str, item_id: str) -> None:
        with self.lock:
            _, n = self._by_name(name)
            box = n.get("inbox") or []
            if not any(it["id"] == item_id for it in box):
                raise Refused(f"{name} already took it")
            n["inbox"] = [it for it in box if it["id"] != item_id]
            self._save()

    @staticmethod
    def _game(g: dict) -> dict:
        c = g.get("counts") if isinstance(g.get("counts"), dict) else {}
        return {"id": _text(g.get("id"), 40), "title": _text(g.get("title"), 200), "state": _text(g.get("state"), 20),
                "completed": _int(g.get("completed")), "total": _int(g.get("total")), "speed": _int(g.get("speed")),
                "folder": _text(g.get("folder"), 300), "message": _text(g.get("message"), 300),
                "error": _text(g.get("error"), 300), "parts": _int(g.get("parts")),
                "reverse": g.get("reverse") is True,
                "counts": {k: _int(c.get(k)) for k in ("done", "error", "failed")}}

    def mission_report(self, name: str, body: dict) -> dict:
        """A follower's check-in: its FitFast queue and the inbox items it took.
        Answers with what's still waiting for it."""
        with self.lock:
            _, n = self._by_name(name)
            if not n.get("installed"):
                raise ValueError("not a follower")
            games = body.get("downloads") if isinstance(body.get("downloads"), list) else []
            n["mission"] = {"commit": _text(body.get("commit"), 40), "running": body.get("running") is True,
                            "at": time.time(), "speed": _int(body.get("speed")),
                            "downloads": [self._game(g) for g in games[:GAMES_MAX] if isinstance(g, dict)]}
            taken = {str(t) for t in body.get("taken") or [] if ITEM_ID.match(str(t))}
            failed = {str(f.get("id")): _text(f.get("error"), 300)
                      for f in body.get("failed") or [] if isinstance(f, dict)}
            box = n.get("inbox") or []
            for it in box:
                what = it.get("label") or it.get("game")
                if it["id"] in failed:
                    verb = "start" if it["kind"] == "download" else it.get("act")
                    self._log(n, f"couldn't {verb} {what}: {failed[it['id']]}")
                elif it["id"] in taken and it["kind"] == "download":
                    self._log(n, f"took the download: {what}")
            n["inbox"] = [it for it in box if it["id"] not in taken and it["id"] not in failed]
            self._save()
            return {"inbox": n["inbox"]}

    # ── copies onto followers ────────────────────────────────────────────────
    def _save_copies(self, force: bool = True) -> None:
        if force or time.time() - self._copies_saved > COPY_SAVE_S:
            U.write_json(self.state / "copies.json", self.copies)
            self._copies_saved = time.time()

    @staticmethod
    def _limit(v) -> float:
        """A speed limit in MB/s; 0 is none."""
        try:
            x = float(v or 0)
        except (TypeError, ValueError):
            raise ValueError("the speed limit is a number of MB/s (0 for none)") from None
        if not 0 <= x <= LIMIT_MAX:
            raise ValueError(f"the speed limit is between 0 (none) and {LIMIT_MAX} MB/s")
        return round(x, 1)

    def _copy(self, cid: str) -> dict:
        if not COPY_ID.match(cid):
            raise ValueError("bad copy id")
        c = self.copies.get(cid)
        if c is None:
            raise NoCopy(cid)
        return c

    def copy_report(self, cid: str, body: dict) -> dict:
        """An agent's check-in: where its copy is. Answers with what the page wants of it.
        The first report creates the copy, with the agent's own settings (`wish`) as the start."""
        if not COPY_ID.match(cid):
            raise ValueError("bad copy id")
        state = str(body.get("state") or "")
        if state not in COPY_STATES:
            raise ValueError(f"bad state {state!r}")
        ap = body.get("applied") if isinstance(body.get("applied"), dict) else {}
        applied = {"paused": ap.get("paused") is True,
                   "limit": self._limit(ap.get("limit")) if ap.get("limit") is not None else None}
        wish = body.get("wish") if isinstance(body.get("wish"), dict) else {}
        with self.lock:
            c = self.copies.get(cid)
            if c is None:
                if len(self.copies) >= COPIES_MAX:
                    raise Refused(f"{COPIES_MAX} copies are tracked already: forget finished ones on the page")
                c = self.copies[cid] = {"id": cid, "created": time.time(), "finished": 0.0,
                                        "want": {"paused": wish.get("paused") is True,
                                                 "limit": self._limit(wish.get("limit"))}}
            before = (c.get("state"), c.get("error"))
            c.update({"title": _text(body.get("title"), 200), "src": _text(body.get("src"), 500),
                      "dest": _text(body.get("dest"), 500), "host": _text(body.get("host"), 100),
                      "state": state, "done": _int(body.get("done")), "total": _int(body.get("total")),
                      "files": _int(body.get("files")), "filesDone": _int(body.get("filesDone")),
                      "speed": _int(body.get("speed")), "file": _text(body.get("file"), 300),
                      "error": _text(body.get("error"), 1000), "applied": applied,
                      "verify": body.get("verify") is True,
                      "log": [_text(x, 300) for x in (body.get("log") or [])[-LOG_LINES:] if isinstance(x, str)],
                      "at": time.time()})
            if state in COPY_ENDED and not c.get("finished"):
                c["finished"] = time.time()
            elif state not in COPY_ENDED:
                c["finished"] = 0.0
            self._save_copies(force=(state, c["error"]) != before)
            return {"want": c["want"]}

    def copy_control(self, cid: str, body: dict) -> dict:
        """From the page: pause or resume, or a new speed limit. The agent picks it up when it next reports."""
        with self.lock:
            c = self._copy(cid)
            if c.get("state") in COPY_ENDED:
                raise Refused("that copy is over")
            want = dict(c["want"])
            if "paused" in body:
                want["paused"] = body["paused"] is True
            if "limit" in body:
                want["limit"] = self._limit(body["limit"])
            c["want"] = want
            self._save_copies()
            return self._copy_view(c, time.time())

    def copy_forget(self, cid: str) -> None:
        with self.lock:
            c = self._copy(cid)
            if c.get("state") not in COPY_ENDED + ("stopped",) and time.time() - c.get("at", 0) <= COPY_AWAY_S:
                raise Refused("its agent is still at it: wait until it's done, or stop the agent")
            del self.copies[cid]
            self._save_copies()

    @staticmethod
    def _copy_view(c: dict, now: float) -> dict:
        v = {k: c.get(k) for k in ("id", "title", "src", "dest", "host", "state", "done", "total", "files",
                                   "filesDone", "speed", "file", "error", "applied", "want", "verify", "log",
                                   "created", "finished", "at")}
        v["away"] = now - (c.get("at") or 0) > COPY_AWAY_S
        return v

    def copy_list(self) -> list[dict]:
        now = time.time()
        with self.lock:
            return [self._copy_view(c, now) for c in sorted(self.copies.values(), key=lambda c: -c.get("created", 0))]

    def node_list(self) -> list[dict]:
        now = time.time()
        out = []
        with self.lock:
            for n in sorted(self.nodes.values(), key=lambda n: (len(n["name"]), n["name"])):
                v = {k: n.get(k) for k in ("name", "mac", "ip", "cpu", "ram", "disk", "data", "state",
                                           "step", "done", "total", "error", "installed", "lastSeen",
                                           "first", "uptime", "log", "mission")}
                v["inbox"] = [{k: it.get(k) for k in ("id", "kind", "label", "links", "game", "act", "at")}
                              for it in n.get("inbox") or []]
                if n.get("installed") and now - (n.get("lastSeen") or 0) > OFFLINE_S and n.get("state") == "online":
                    v["state"] = "offline"
                if n.get("state") == "countdown" and n.get("cancel"):
                    v["step"] = "cancel asked; the stick stops within 5 s"
                out.append(v)
        return out

    def status(self) -> dict:
        try:
            sticks, sticks_error = U.sticks(), ""
        except Exception as e:
            sticks, sticks_error = [], str(e)
        return {"master": self.master(), "image": self.image_info(), "building": self.builder.busy,
                "free": U.nix_free(), "minFree": self.min_free, "countdown": self.countdown, "sticks": sticks,
                "sticksError": sticks_error, "nodes": self.node_list(), "cache": self.cache.info(),
                "wifi": self.wifi_info(), "copies": self.copy_list(), "phones": self.phone_list()}

    # ── phones (phone/) ──────────────────────────────────────────────────────
    def _save_phones(self) -> None:
        U.write_json(self.state / "phones.json", self.phones, mode=0o600)

    @staticmethod
    def _phone_facts(body: dict) -> dict:
        try:
            ip = ipaddress.ip_address(str(body.get("ip") or ""))
        except ValueError:
            raise ValueError("bad ip: the phone must be on Wi-Fi") from None
        if not any(ip in n for n in LAN_NETS if n.version == ip.version):
            raise ValueError(f"{ip} isn't an address on this network")
        port = body.get("port")
        if not isinstance(port, int) or isinstance(port, bool) or not 1024 <= port <= 65535:
            raise ValueError("bad port")
        battery = body.get("battery")
        if not isinstance(battery, int) or isinstance(battery, bool) or not 0 <= battery <= 100:
            battery = None
        vols, seen = [], set()
        for v in body.get("volumes") if isinstance(body.get("volumes"), list) else []:
            if len(vols) >= PHONE_VOLUMES_MAX:
                break
            if isinstance(v, dict) and VOLUME.match(str(v.get("name") or "")) and v["name"] not in seen:
                seen.add(v["name"])
                vols.append({"name": v["name"], "free": _int(v.get("free")), "total": _int(v.get("total")),
                             "reserve": _int(v.get("reserve"))})
        return {"model": _text(body.get("model"), 100), "android": _text(body.get("android"), 20),
                "app": _text(body.get("app"), 20), "ip": str(ip), "port": port, "battery": battery,
                "charging": body.get("charging") is True, "volumes": vols}

    def phone_hello(self, body: dict, auth: str = "") -> dict:
        """A phone's check-in. Pairs it on its first hello (the only reply that carries its token);
        after that its token must come along, unless the page allowed a Re-pair."""
        pid = str(body.get("id") or "")
        if not PHONE_ID.match(pid):
            raise ValueError("bad phone id")
        facts = self._phone_facts(body)
        given = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
        with self.lock:
            p = self.phones.get(pid)
            token = ""
            if p is None:
                if len(self.phones) >= PHONES_MAX:
                    raise Refused(f"{PHONES_MAX} phones are paired already: forget one on the page")
                taken = {x.get("name") for x in self.phones.values()}
                name = next(f"phone{i}" for i in range(1, 1000) if f"phone{i}" not in taken)
                p = self.phones[pid] = {"name": name, "created": time.time()}
                token = secrets.token_urlsafe(32)
            elif p.get("repair"):
                token = secrets.token_urlsafe(32)
            elif not (given and hmac.compare_digest(given.encode(), str(p.get("token", "")).encode())):
                raise Refused(f"{p['name']} is paired already: press Re-pair for it on the homelab page first")
            if token:
                p.update(token=token, repair=False, paired=time.time())
            p.update(facts, lastSeen=time.time())
            self._save_phones()
            out = {"name": p["name"], "interval": 60}
            if token:
                out["token"] = token
            return out

    def _phone(self, name: str) -> tuple[str, dict]:
        for pid, p in self.phones.items():
            if p.get("name") == name:
                return pid, p
        raise KeyError(name)

    def phone_repair(self, name: str) -> dict:
        """From the page: the phone's next hello gets a new token (the old one stops working then)."""
        with self.lock:
            _, p = self._phone(name)
            p["repair"] = True
            self._save_phones()
            return self._phone_view(p, time.time())

    def phone_forget(self, name: str) -> None:
        """Drops the phone and its token. Nothing on the phone is touched."""
        with self.lock:
            pid, _ = self._phone(name)
            del self.phones[pid]
            self._save_phones()

    def phone_target(self, name: str) -> tuple[str, str]:
        """Where a phone's WebDAV is, and its token, for reading its files (phonefs). The token stays here."""
        with self.lock:
            _, p = self._phone(name)
            if not p.get("token"):
                raise Refused(f"{name} isn't paired")
            if time.time() - (p.get("lastSeen") or 0) > PHONE_OFFLINE_S:
                raise Refused(f"{name} is offline: start the app on the phone")
            return f"http://{p['ip']}:{p['port']}", p["token"]

    @staticmethod
    def _phone_view(p: dict, now: float) -> dict:
        v = {k: p.get(k) for k in ("name", "model", "android", "app", "ip", "port", "battery", "charging",
                                   "volumes", "lastSeen", "created", "paired")}
        v["state"] = "online" if now - (p.get("lastSeen") or 0) <= PHONE_OFFLINE_S else "offline"
        v["repair"] = bool(p.get("repair"))
        return v

    def phone_list(self) -> list[dict]:
        now = time.time()
        with self.lock:
            return [self._phone_view(p, now) for p in
                    sorted(self.phones.values(), key=lambda p: int(str(p.get("name", "phone0"))[5:] or 0))]
