#!/usr/bin/env python3
"""archive-agent: pack folders into checked archives on the homelab or the phone,
for moving a PC to a new OS. The homelab page follows and steers it.

    archive-agent.py --id pc-essentials --title "PC essentials" items.json

items.json is a list of items:
    {"name": "wsl-projects", "root": "/home/albus", "paths": ["projects"],
     "exclude": ["node_modules"], "store": "homelab", "live": false}

Per item: tar of `paths` (relative to `root`, read here) -> the stream is hashed
here and sent over ssh -> zstd compresses it on the homelab, with its CPUs, not
this PC's -> written to <dest>/<name>.tar.zst.part, or streamed on to the phone
with rclone rcat. Then the archive is decompressed where it lies and hashed again:
only when that matches the hash of what was sent is it renamed to <name>.tar.zst,
with <name>.sha256 next to the manifest, and recorded in <dest>/manifest.json (on
the homelab, for both stores) as safe. A rerun skips items whose source hasn't
changed since (bytes, entries, newest mtime), so running it again later sends only
what changed.

It checks in with the nodes service as copy-agent does (POST /api/copies/<id>/report)
and takes Pause and the speed limit (MB/s, 1 MB = 1024 KiB) from the reply. Both
apply at once: this agent is the throttle. Paused for more than 10 min, the item in
flight is dropped and sent again from its start on Resume. Before each item it
waits until its store has the item's raw size free (+10 GB on the homelab, +1 GB
on the phone, whose app keeps its own reserve too), so a full disk never fails it.
`live` items (folders in use while copied) take tar's "file changed" and
unreadable files as warnings. Excludes follow copy-agent's rules, relative to
`root`. Standard library only.
"""
from __future__ import annotations

import argparse
import collections
import fcntl
import fnmatch
import hashlib
import json
import os
import re
import shlex
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
STORES = ("homelab", "phone")
CHUNK = 1 << 20
MIB = 1 << 20
GIB = 1 << 30
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=15",
       "-o", "ServerAliveCountMax=8"]
BACKOFF = (30, 60, 120)
TRIES = 3                   # attempts per item and run
PAUSE_DROP_S = 600          # paused longer than this, the item in flight is dropped
SPACE_RECHECK_S = 60
SPEED_WINDOW_S = 20
MARGIN = {"homelab": 10 * GIB, "phone": 1 * GIB}
END_REPORT_S = 600
SHARE = "/home/dumbledoor/gameshare/games"
PHONE_DIR = "internal/migration"  # the archives' folder on the phone

# Sourced on the homelab before any phone command: $RC is rclone, $REM the folder on
# the phone. The token is read there from the nodes service's phones.json, so it
# never crosses the network to this machine and never shows in a command line.
PHONE_PRELUDE = r"""
RC=__SHARE__/.nodes/roots/pc-prefetch/bin/rclone
REM=:webdav:__PHONE_DIR__
eval "$(python3 - <<'PY'
import json, shlex
d = json.load(open("__SHARE__/.nodes/phones.json"))
r = [p for p in d.values() if p.get("name") == "__PHONE__"][0]
print("export RCLONE_WEBDAV_URL=%s RCLONE_WEBDAV_BEARER_TOKEN=%s"
      % (shlex.quote("http://%s:%d/" % (r["ip"], r["port"])), shlex.quote(r["token"])))
PY
)"
export RCLONE_WEBDAV_VENDOR=other RCLONE_CONFIG=/nonexistent
"""


class Stopped(Exception):
    pass


class Dropped(Exception):
    """The item in flight was dropped (a long pause): send it again later."""


class ItemFailed(Exception):
    pass


def excluded(rel: str, is_dir: bool, patterns: list[str]) -> bool:
    """copy-agent's rules: a leading / anchors at the root, a trailing / means folders
    only, a pattern with a / matches a path, otherwise a name at any depth."""
    name = rel.rsplit("/", 1)[-1]
    for p in patterns:
        if p.endswith("/") and not is_dir:
            continue
        q = p.rstrip("/")
        if q.startswith("/"):
            if fnmatch.fnmatchcase(rel, q[1:]):
                return True
        elif "/" in q:
            if fnmatch.fnmatchcase(rel, q) or fnmatch.fnmatchcase(rel, "*/" + q):
                return True
        elif fnmatch.fnmatchcase(name, q):
            return True
    return False


def scan(item: dict) -> tuple[list[str], int, int, int, list[str]]:
    """What tar will read: (entries relative to root, bytes, entries, newest mtime_ns, missing)."""
    root, patterns = item["root"], item.get("exclude") or []
    entries, size, newest, missing = [], 0, 0, []

    def add(rel: str, st: os.stat_result) -> None:
        nonlocal size, newest
        entries.append(rel)
        newest = max(newest, st.st_mtime_ns)
        if stat.S_ISREG(st.st_mode):
            size += st.st_size

    for top in item["paths"]:
        top = top.strip("/")
        full = os.path.join(root, top)
        try:
            st = os.lstat(full)
        except OSError:
            missing.append(top)
            continue
        if not stat.S_ISDIR(st.st_mode):
            if stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
                add(top, st)
            continue
        add(top, st)
        for dirpath, dirs, files in os.walk(full, onerror=lambda e: None):
            rel_dir = os.path.relpath(dirpath, root).replace(os.sep, "/")
            keep = []
            for d in sorted(dirs):
                rel = f"{rel_dir}/{d}"
                if excluded(rel, True, patterns):
                    continue
                try:
                    st = os.lstat(os.path.join(dirpath, d))
                except OSError:
                    continue
                add(rel, st)  # a link to a folder is stored as the link
                if stat.S_ISDIR(st.st_mode):
                    keep.append(d)
            dirs[:] = keep
            for f in sorted(files):
                rel = f"{rel_dir}/{f}"
                if excluded(rel, False, patterns):
                    continue
                try:
                    st = os.lstat(os.path.join(dirpath, f))
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
                    add(rel, st)
    return entries, size, len(entries), newest, missing


def size_text(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or unit == "TiB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return str(n)


class Agent:
    def __init__(self, a: argparse.Namespace, items: list[dict]) -> None:
        self.a = a
        self.items = items
        self.url = f"{a.nodes_url.rstrip('/')}/api/copies/{a.id}/report"
        self.D = shlex.quote(a.dest)
        self.margin = None if a.margin_gib is None else int(a.margin_gib * GIB)
        self.prelude = (open(a.phone_prelude).read() if a.phone_prelude else PHONE_PRELUDE) \
            .replace("__SHARE__", SHARE).replace("__PHONE_DIR__", PHONE_DIR).replace("__PHONE__", a.phone)
        self.want = {"paused": False, "limit": float(a.limit)}
        self.state, self.error, self.file = "starting", "", ""
        self.manifest: dict = {"items": {}}
        self.cur: dict | None = None
        self.cur_sent = 0
        self.samples: collections.deque[tuple[float, int]] = collections.deque()
        self.events: collections.deque[str] = collections.deque(maxlen=40)
        self.unreachable = False
        self.quit = threading.Event()
        self.procs: list[subprocess.Popen] = []
        for it in items:
            it.update(state="scanning", sent=0, packed=0, error="", size=0, files=0, tries=0)

    def event(self, msg: str) -> None:
        line = time.strftime("%H:%M:%S ") + msg
        print(line, flush=True)
        self.events.append(line)

    # ── running things on the homelab ────────────────────────────────────────
    def remote(self, script: str) -> list[str]:
        script = "set -o pipefail\n" + script
        if self.a.dest_host == "local":
            return ["bash", "-c", script]
        return SSH + [self.a.dest_host, "bash -c " + shlex.quote(script)]

    def popen(self, script: str, **kw) -> subprocess.Popen:
        p = subprocess.Popen(self.remote(script), start_new_session=True, **kw)
        self.procs.append(p)
        return p

    def kill_all(self) -> None:
        for p in self.procs:
            if p.poll() is None:
                try:
                    os.killpg(p.pid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError):
                    pass
        for p in self.procs:
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                p.wait()
        self.procs = []

    def run_remote(self, script: str, data: bytes | None = None) -> str:
        """Run a script on the homelab and return its output; stoppable while it runs."""
        p = self.popen(script, stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        out: dict[str, bytes] = {}
        t = threading.Thread(target=lambda: out.update(zip(("o", "e"), p.communicate(data))), daemon=True)
        t.start()
        while t.is_alive():
            if self.quit.is_set():
                self.kill_all()
                raise Stopped()
            t.join(0.5)
        self.procs.remove(p)
        if p.returncode:
            err = out.get("e", b"").decode("utf-8", "replace").strip()
            raise ItemFailed(f"the homelab said (code {p.returncode}): {err[-300:]}")
        return out.get("o", b"").decode("utf-8", "replace").strip()

    def phone(self, script: str) -> str:
        return self.prelude + script

    # ── the stores ───────────────────────────────────────────────────────────
    def free(self, store: str) -> int | None:
        if store == "homelab":
            out = self.run_remote(f"mkdir -p {self.D} && df -B1 --output=avail {self.D} | tail -1")
            return int(out) if out.isdigit() else None
        if self.a.no_phone_check:
            return 1 << 60
        try:
            with urllib.request.urlopen(f"{self.a.nodes_url.rstrip('/')}/api/status", timeout=10) as r:
                phones = json.loads(r.read()).get("phones") or []
        except Exception:
            return None
        for p in phones:
            if p.get("name") == self.a.phone and p.get("state") == "online":
                for v in p.get("volumes") or []:
                    if v.get("name") == "internal":
                        return int(v.get("free") or 0)
        return None

    def put_script(self, it: dict) -> str:
        x = shlex.quote(it["name"])
        if it["store"] == "homelab":
            return f"mkdir -p {self.D} && zstd -T0 -3 -q -f -o {self.D}/{x}.tar.zst.part"
        pack = "" if self.a.pack_here or self.a.raw else "zstd -T0 --adapt=min=3,max=12 -q -c | "
        if self.a.curl_put and re.fullmatch(r"[A-Za-z0-9._-]+", it["name"]):
            # rclone can't stream to a plain WebDAV server: rcat spools the whole stream to
            # the homelab's /tmp first. curl -T - streams it (chunked) with nothing on disk;
            # the token goes in through a builtin, never on a command line.
            url = f'"${{RCLONE_WEBDAV_URL}}{PHONE_DIR}/{it["name"]}.tar.zst.part"'
            put = ('curl -sS --fail -o /dev/null -H Expect: '
                   '-H @<(printf "Authorization: Bearer %s\\n" "$RCLONE_WEBDAV_BEARER_TOKEN") '
                   f'-T - {url}')
            return self.phone(f'$RC mkdir "$REM" -q && {pack}{put}')
        return self.phone(f'$RC mkdir "$REM" -q && {pack}$RC rcat "$REM/"{x}.tar.zst.part -q')

    def check_script(self, it: dict) -> str:
        x = shlex.quote(it["name"])
        if it["store"] == "homelab":
            return (f"zstd -t -q {self.D}/{x}.tar.zst.part && "
                    f"zstd -dcq {self.D}/{x}.tar.zst.part | sha256sum | cut -c1-64")
        # -f: a --raw item is a plain tar, which zstd passes through as is
        return self.phone(f'$RC cat "$REM/"{x}.tar.zst.part -q | zstd -dcqf | sha256sum | cut -c1-64')

    def commit_script(self, it: dict, sha: str) -> str:
        x = shlex.quote(it["name"])
        line = shlex.quote(f"{sha}  {it['name']}.tar\n")
        mark = f"printf %s {line} > {self.D}/{x}.sha256"
        if it["store"] == "homelab":
            return (f"mv -f {self.D}/{x}.tar.zst.part {self.D}/{x}.tar.zst && {mark} && "
                    f"stat -c %s {self.D}/{x}.tar.zst")
        return self.phone(f'$RC moveto "$REM/"{x}.tar.zst.part "$REM/"{x}.tar.zst -q && {mark} && '
                          f'$RC lsjson "$REM/"{x}.tar.zst | python3 -c '
                          f'"import json,sys; print(json.load(sys.stdin)[0][\'Size\'])"')

    def drop_script(self, it: dict) -> str:
        x = shlex.quote(it["name"])
        if it["store"] == "homelab":
            return f"rm -f {self.D}/{x}.tar.zst.part"
        return self.phone(f'$RC deletefile "$REM/"{x}.tar.zst.part -q 2>/dev/null; true')

    # ── the manifest ─────────────────────────────────────────────────────────
    def load_manifest(self) -> None:
        out = self.run_remote(f"cat {self.D}/manifest.json 2>/dev/null || echo '{{}}'")
        try:
            m = json.loads(out or "{}")
        except ValueError:
            m = {}
        self.manifest = m if isinstance(m.get("items"), dict) else {"items": {}}

    def save_manifest(self) -> None:
        self.manifest["updated"] = time.time()
        data = json.dumps(self.manifest, indent=1, sort_keys=True).encode()
        self.run_remote(f"mkdir -p {self.D} && umask 077 && cat > {self.D}/manifest.json.tmp && "
                        f"mv -f {self.D}/manifest.json.tmp {self.D}/manifest.json", data)

    # ── one item ─────────────────────────────────────────────────────────────
    def wait_paused(self, t_pause: float) -> None:
        while self.want["paused"]:
            if self.quit.is_set():
                raise Stopped()
            if self.state != "paused":
                self.state = "paused"
                self.event("paused")
            if time.time() - t_pause > PAUSE_DROP_S:
                raise Dropped()
            time.sleep(0.5)

    def send(self, it: dict, listing: str) -> tuple[str, int, list[str]]:
        tar = ["tar", "-C", it["root"], "--no-recursion", "--null", "--verbatim-files-from", "-T", listing,
               "-cf", "-"]
        if it.get("live"):
            tar[1:1] = ["--ignore-failed-read", "--warning=no-file-changed", "--warning=no-file-removed"]
        if shutil_which("nice"):
            tar = ["nice", "-n", "19"] + (["ionice", "-c3"] if shutil_which("ionice") else []) + tar
        t = subprocess.Popen(tar, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        self.procs.append(t)
        r = self.popen(self.put_script(it), stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        # --pack-here: phone items are compressed on this machine (the homelab only relays)
        z = None
        if self.a.pack_here and not self.a.raw and it["store"] == "phone":
            zc = [self.a.zstd, "-T0", "-3", "-q", "-c"]
            if shutil_which("nice"):
                zc = ["nice", "-n", "10"] + zc
            z = subprocess.Popen(zc, stdin=subprocess.PIPE, stdout=r.stdin,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
            self.procs.append(z)
        sink = z.stdin if z else r.stdin
        errs: dict[str, list[str]] = {"tar": [], "put": []}

        def tail(name: str, stream) -> None:
            for raw in stream:
                errs[name].append(raw.decode("utf-8", "replace").rstrip())
                del errs[name][:-50]
        for name, p in (("tar", t), ("put", r)):
            threading.Thread(target=tail, args=(name, p.stderr), daemon=True).start()
        h, sent = hashlib.sha256(), 0
        t0, base, limit = time.time(), 0, self.want["limit"]
        try:
            while True:
                if self.quit.is_set():
                    raise Stopped()
                if self.want["paused"]:
                    self.wait_paused(time.time())
                    self.state = "copying"
                    self.event("resumed")
                    t0, base = time.time(), sent
                if self.want["limit"] != limit:
                    limit, t0, base = self.want["limit"], time.time(), sent
                    self.event(f"speed limit: {f'{limit:g} MB/s' if limit else 'none'}")
                chunk = t.stdout.read(CHUNK)
                if not chunk:
                    break
                h.update(chunk)
                if limit:
                    due = t0 + (sent + len(chunk) - base) / (limit * MIB)
                    if due > time.time():
                        time.sleep(due - time.time())
                sink.write(chunk)
                sent += len(chunk)
                self.cur_sent = sent
            if z:
                z.stdin.close()
                if z.wait():
                    self.kill_all()
                    raise ItemFailed(f"zstd here stopped (code {z.returncode})")
            r.stdin.close()
            rc_put, rc_tar = r.wait(), t.wait()
        except BrokenPipeError:
            if z:
                try:
                    r.stdin.close()
                except OSError:
                    pass
                z.wait()
            r.wait()
            t.kill()
            t.wait()
            raise ItemFailed("the homelab stopped taking the stream: " + " / ".join(errs["put"][-3:]))
        except (Stopped, Dropped):
            self.kill_all()
            raise
        finally:
            for p in (t, r, z):
                if p is not None and p in self.procs and p.poll() is not None:
                    self.procs.remove(p)
        time.sleep(0.2)  # the stderr readers catch up
        warn = [ln for ln in errs["tar"] if ln]
        if rc_put:
            raise ItemFailed(f"storing failed (code {rc_put}): " + " / ".join(errs["put"][-3:]))
        if rc_tar == 1 and it.get("live"):
            pass
        elif rc_tar:
            raise ItemFailed(f"tar stopped (code {rc_tar}): " + " / ".join(warn[-3:]))
        return h.hexdigest(), sent, warn

    def process(self, it: dict) -> None:
        name = it["name"]
        entries, size, files, newest, missing = scan(it)
        it.update(size=size, files=files)
        print_fp = f"{size}:{files}:{newest}"
        prev = self.manifest["items"].get(name)
        if prev and prev.get("fingerprint") == print_fp and prev.get("store") == it["store"]:
            it.update(state="safe", packed=prev.get("packed", 0), sent=size)
            self.event(f"{name}: unchanged since {time.strftime('%Y-%m-%d %H:%M', time.localtime(prev['at']))}, skipped")
            return
        if missing:
            self.event(f"{name}: not there, left out: {', '.join(missing)}")
        # room first: wait, never fail, until the store can take it (uncompressed, unless the
        # item says how well it packs: "ratio"; games barely do)
        need = int(size * float(it.get("ratio", 1.0))) + (self.margin if self.margin is not None else MARGIN[it["store"]])
        while True:
            free = self.free(it["store"])
            if free is not None and free >= need:
                break
            it["state"] = self.state = "waiting"
            self.error = (f"{name} needs {size_text(need)} free on the {it['store']}, it has "
                          + (size_text(free) if free is not None else "an unknown amount (is it online?)"))
            self.event(self.error + f"; checking again in {SPACE_RECHECK_S} s")
            if self.quit.wait(SPACE_RECHECK_S):
                raise Stopped()
        self.error = ""
        self.state, it["state"], self.cur, self.cur_sent = "copying", "sending", it, 0
        self.file = f"{name} ({it['store']})"
        self.event(f"{name}: sending {files} entries, {size_text(size)} -> {it['store']}")
        with tempfile.NamedTemporaryFile("wb", prefix="archive-agent-", suffix=".list") as lst:
            lst.write(b"".join(e.encode("utf-8", "surrogateescape") + b"\0" for e in entries))
            lst.flush()
            try:
                sha, sent, warn = self.send(it, lst.name)
            except (ItemFailed, Dropped):
                self.kill_all()
                try:
                    self.run_remote(self.drop_script(it))
                except ItemFailed:
                    pass
                raise
        for w in warn[-5:]:
            self.event(f"{name}: tar: {w}")
        it["sent"], it["state"] = sent, "checking"
        self.file = f"{name}: checking on the {it['store']}"
        self.event(f"{name}: sent {size_text(sent)}; decompressing it on the {it['store']} to check")
        got = self.run_remote(self.check_script(it))
        if got != sha:
            self.run_remote(self.drop_script(it))
            raise ItemFailed(f"{name}: the archive doesn't match what was sent ({got[:12]} != {sha[:12]})")
        packed = self.run_remote(self.commit_script(it, sha))
        it.update(state="safe", packed=int(packed) if packed.isdigit() else 0)
        self.manifest["items"][name] = {
            "name": name, "store": it["store"], "root": it["root"], "paths": it["paths"],
            "exclude": it.get("exclude") or [], "size": size, "files": files, "fingerprint": print_fp,
            "sha256": sha, "packed": it["packed"], "sent": sent, "warnings": warn[-20:], "at": time.time(),
            "file": f"{name}.tar.zst"}
        self.save_manifest()
        ratio = f", {100 * it['packed'] / sent:.0f}% of its size" if sent else ""
        self.event(f"{name}: safe on the {it['store']} ({size_text(it['packed'])}{ratio})")

    # ── reporting ────────────────────────────────────────────────────────────
    def done_bytes(self) -> int:
        n = sum(it["size"] for it in self.items if it["state"] == "safe")
        if self.cur is not None and self.cur["state"] in ("sending", "checking"):
            n += min(self.cur_sent, self.cur["size"])
        return n

    def speed(self) -> int:
        if self.state != "copying" or len(self.samples) < 2:
            return 0
        (t0, d0), (t1, d1) = self.samples[0], self.samples[-1]
        return max(0, int((d1 - d0) / max(0.1, t1 - t0)))

    def report(self) -> bool:
        now, done = time.time(), self.done_bytes()
        self.samples.append((now, done))
        while self.samples and now - self.samples[0][0] > SPEED_WINDOW_S:
            self.samples.popleft()
        body = {"title": self.a.title, "src": self.a.src_label, "dest": self.a.dest_label, "host": self.a.host,
                "state": self.state, "done": done, "total": sum(it["size"] for it in self.items),
                "files": len(self.items), "filesDone": sum(it["state"] == "safe" for it in self.items),
                "speed": self.speed(), "file": self.file if self.state == "copying" else "", "error": self.error,
                "verify": True, "wish": self.want,
                "applied": {"paused": self.state == "paused", "limit": self.want["limit"]},
                "log": list(self.events)[-30:], "mode": "archive",
                "items": [{k: it.get(k) for k in ("name", "store", "size", "files", "sent", "packed", "state", "error")}
                          for it in self.items]}
        try:
            req = urllib.request.Request(self.url, data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=5) as r:
                w = json.loads(r.read()).get("want") or {}
            self.want = {"paused": w.get("paused") is True, "limit": float(w.get("limit") or 0)}
        except Exception as e:
            if not self.unreachable:
                self.event(f"can't reach the homelab page ({e}); carrying on as last told")
                self.unreachable = True
            return False
        if self.unreachable:
            self.event("the homelab page answers again")
            self.unreachable = False
        return True

    def reporter(self) -> None:
        while not self.quit.is_set():
            self.report()
            self.quit.wait(self.a.every)

    # ── the run ──────────────────────────────────────────────────────────────
    def run(self) -> int:
        threading.Thread(target=self.reporter, daemon=True).start()
        try:
            self.load_manifest()
            self.event(f"{self.a.title}: {len(self.items)} items; manifest has "
                       f"{len(self.manifest['items'])} from before")
            for it in self.items:  # sizes first, so the page shows the whole job
                self.file = f"scanning {it['name']}"
                _, it["size"], it["files"], _, _ = scan(it)
                it["state"] = "pending"
                if self.quit.is_set():
                    raise Stopped()
            self.event(f"{size_text(sum(it['size'] for it in self.items))} in all")
            self.state = "copying"
            for it in self.items:
                while True:
                    try:
                        self.process(it)
                        break
                    except Dropped:
                        it["state"] = "pending"
                        self.event(f"{it['name']}: paused too long; it starts over on Resume")
                        while self.want["paused"]:
                            if self.quit.wait(0.5):
                                raise Stopped()
                        self.state = "copying"
                    except ItemFailed as e:
                        it["tries"] += 1
                        it["error"] = str(e)
                        if it["tries"] >= TRIES:
                            it["state"] = "failed"
                            self.event(f"{it['name']}: failed {TRIES} times, moving on: {e}")
                            break
                        delay = BACKOFF[min(it["tries"] - 1, len(BACKOFF) - 1)] * self.a.retry_scale
                        it["state"] = self.state = "waiting"
                        self.error = str(e)
                        self.event(f"{e}; trying again in {delay} s")
                        if self.quit.wait(delay):
                            raise Stopped()
                        self.state, self.error = "copying", ""
                    finally:
                        self.cur = None
            failed = [it["name"] for it in self.items if it["state"] != "safe"]
            if failed:
                self.state, self.error = "failed", "not safe yet: " + ", ".join(failed) + " (run it again)"
            else:
                self.state, self.error = "done", ""
            self.file = ""
            self.event("all items safe" if not failed else self.error)
        except Stopped:
            self.kill_all()
            self.state = "stopped"
            self.event("stopped; run the agent again to carry on (safe items are skipped)")
        except ItemFailed as e:  # the manifest or the homelab itself
            self.kill_all()
            self.state, self.error = "failed", str(e)
            self.event(str(e))
        self.quit.set()
        end = time.time()
        while not self.report() and time.time() - end < self.a.give_up:
            time.sleep(min(10, self.a.every))
        return {"done": 0, "failed": 1}.get(self.state, 3)


def shutil_which(cmd: str) -> bool:
    return any(os.access(os.path.join(p, cmd), os.X_OK) for p in os.environ.get("PATH", "").split(os.pathsep))


def load_items(path: str) -> list[dict]:
    items = json.load(open(path))
    names = set()
    for it in items:
        if not isinstance(it, dict) or not NAME.match(str(it.get("name", ""))):
            raise ValueError(f"bad item name: {it!r:.80}")
        if it["name"] in names:
            raise ValueError(f"item {it['name']} twice")
        names.add(it["name"])
        if it.get("store", "homelab") not in STORES:
            raise ValueError(f"{it['name']}: store is homelab or phone")
        it.setdefault("store", "homelab")
        if not os.path.isabs(str(it.get("root", ""))) or not it.get("paths"):
            raise ValueError(f"{it['name']}: needs an absolute root and paths")
    return items


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--id", required=True, help="the job's id on the page: [a-z0-9_-], up to 40")
    ap.add_argument("--title", required=True)
    ap.add_argument("--master", default="192.168.1.11:8080", help="the homelab page's host:port")
    ap.add_argument("--nodes-url", help="the nodes service's base URL (default http://<master>/svc/nodes)")
    ap.add_argument("--dest-host", default="homelab", help="ssh host of the homelab, or 'local'")
    ap.add_argument("--dest", default=f"{SHARE}/.migration", help="the archives' folder on the homelab")
    ap.add_argument("--phone", default="phone1", help="the phone's name at the nodes service")
    ap.add_argument("--phone-prelude", help="(tests) a file to source instead of the phone setup")
    ap.add_argument("--no-phone-check", action="store_true", help="(tests) don't ask the nodes service for space")
    ap.add_argument("--retry-scale", type=float, default=1.0, help="(tests) scales the waits between tries")
    ap.add_argument("--limit", type=float, default=0, help="MB/s to start with (0: none); the page can change it")
    ap.add_argument("--every", type=float, default=3.0, help="seconds between check-ins")
    ap.add_argument("--give-up", type=float, default=END_REPORT_S)
    ap.add_argument("--host", default=socket.gethostname(), help="this machine's name on the page")
    ap.add_argument("--src-label", default="this PC")
    ap.add_argument("--dest-label", default="homelab .migration + phone")
    ap.add_argument("--pack-here", action="store_true",
                    help="compress phone items on this machine, not on the homelab (it only relays them)")
    ap.add_argument("--zstd", default="zstd", help="the zstd to use with --pack-here")
    ap.add_argument("--curl-put", action="store_true",
                    help="upload phone items with curl (streams) instead of rclone rcat (spools to /tmp)")
    ap.add_argument("--raw", action="store_true",
                    help="phone items go as plain tar, not compressed anywhere (same file name; "
                         "the check and the restore unpack with zstd -dcqf, which passes it through)")
    ap.add_argument("--margin-gib", type=float, help="free space to leave on the store (default: 10 GiB homelab, 1 GiB phone)")
    ap.add_argument("items")
    a = ap.parse_args(argv)
    if not ID.match(a.id):
        ap.error("--id: lowercase letters, digits, _ and -, up to 40")
    try:
        items = load_items(a.items)
    except (OSError, ValueError) as e:
        ap.error(f"{a.items}: {e}")
    a.nodes_url = a.nodes_url or f"http://{a.master}/svc/nodes"
    lock = open(os.path.join(tempfile.gettempdir(), f"archive-agent-{a.id}.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print(f"another agent is already running {a.id}", file=sys.stderr)
        return 2
    agent = Agent(a, items)
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda *_: agent.quit.set())
    return agent.run()


if __name__ == "__main__":
    sys.exit(main())
