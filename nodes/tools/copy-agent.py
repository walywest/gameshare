#!/usr/bin/env python3
"""copy-agent: an rsync onto a follower that the homelab page follows and steers.

    copy-agent.py --id gta6 --title "GTA VI onto node1" --master 192.168.1.11:8080 \\
        [--limit 20] [--exclude /darner-backup/] [--verify list.md5] SRC/ node1:/srv/share/Games/X/

It runs rsync (over ssh, at the lowest CPU and disk priority) and checks in with
the homelab's nodes service every 3 s (POST /svc/nodes/api/copies/<id>/report).
How far it is comes from the destination's own file sizes, so it stays right
across restarts. The reply is what the page wants: paused or not, and the speed
limit (MB/s as the page counts them, 1 MB = 1024 KiB; 0 for none). rsync can't
change its limit while it runs, so a new limit restarts it: --append-verify
carries each file on from where it stopped and checks the whole file once it's
complete (append implies inplace: what's copied is always in the file itself).

With --verify (lines "<md5>  <path>", as md5sum writes them), every file in the
list is checked on the destination once the copy is through: done, or failed
with the files that differ.

The homelab never connects to this machine. If it can't be reached, the copy
carries on as last told. Stopping the agent (SIGTERM, Ctrl-C) stops rsync and
keeps what's copied; running it again carries on. Excludes are rsync's, and the
totals follow them for simple patterns: a leading / anchors at the top, a
trailing / means folders only, otherwise a name at any depth. Standard library
only.
"""
from __future__ import annotations

import argparse
import collections
import fcntl
import fnmatch
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
PROGRESS = re.compile(r"^\s*[\d,]+\s+\d+%")
BACKOFF = (10, 20, 40, 80, 160, 300)
SPEED_WINDOW_S = 20
STOP_WAIT_S = 30
END_REPORT_S = 600          # once over, keep trying to tell the homelab for this long
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=15",
       "-o", "ServerAliveCountMax=4"]


def excluded(rel: str, is_dir: bool, patterns: list[str]) -> bool:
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


def source_files(src: str, patterns: list[str]) -> dict[str, int]:
    """Regular files under src (rsync -r without -l skips links), by relative path."""
    out: dict[str, int] = {}
    for root, dirs, files in os.walk(src):
        rel = os.path.relpath(root, src)
        rel = "" if rel == "." else rel.replace(os.sep, "/") + "/"
        dirs[:] = sorted(d for d in dirs if not os.path.islink(os.path.join(root, d))
                         and not excluded(rel + d, True, patterns))
        for f in sorted(files):
            if excluded(rel + f, False, patterns):
                continue
            st = os.lstat(os.path.join(root, f))
            if os.path.isfile(os.path.join(root, f)) and not os.path.islink(os.path.join(root, f)):
                out[rel + f] = st.st_size
    return out


class Dest:
    """Where the copy goes: host:path over ssh, or a local folder."""

    def __init__(self, spec: str, control_dir: str) -> None:
        m = re.match(r"^([^/:]+):(.*)$", spec)
        self.host, self.path = (m.group(1), m.group(2)) if m else (None, spec)
        self.ssh = SSH + ["-o", "ControlMaster=auto", "-o", f"ControlPath={control_dir}/cm-%C",
                          "-o", "ControlPersist=60"]

    def sizes(self) -> dict[str, int]:
        if self.host:
            cmd = f"cd -- {shlex.quote(self.path)} 2>/dev/null || exit 0; find . -type f -printf '%s\\t%P\\n'"
            p = subprocess.run(self.ssh + [self.host, cmd], capture_output=True, text=True, timeout=60,
                               stdin=subprocess.DEVNULL)
            if p.returncode:
                raise RuntimeError(f"can't list the destination: {(p.stderr or '').strip()[-200:]}")
            out = {}
            for line in p.stdout.splitlines():
                size, _, rel = line.partition("\t")
                if rel and size.isdigit():
                    out[rel] = int(size)
            return out
        out = {}
        for root, _, files in os.walk(self.path):
            for f in files:
                full = os.path.join(root, f)
                if os.path.isfile(full) and not os.path.islink(full):
                    out[os.path.relpath(full, self.path).replace(os.sep, "/")] = os.path.getsize(full)
        return out

    def md5_check(self, text: str) -> list[str]:
        """The listed files whose MD5 differs, or that can't be read."""
        if self.host:
            cmd = self.ssh[:len(SSH)] + [self.host, f"cd -- {shlex.quote(self.path)} && md5sum -c --quiet -"]
            p = subprocess.run(cmd, input=text, capture_output=True, text=True, start_new_session=True)
        else:
            p = subprocess.run(["md5sum", "-c", "--quiet", "-"], input=text, capture_output=True, text=True,
                               cwd=self.path, start_new_session=True)
        bad = [ln.rsplit(": ", 1)[0] for ln in p.stdout.splitlines() if re.search(r": FAILED( open or read)?$", ln)]
        if p.returncode not in (0, 1) or (p.returncode == 1 and not bad):
            raise RuntimeError(f"the check stopped (code {p.returncode}): {(p.stderr or p.stdout).strip()[-300:]}")
        return bad


def mb(limit: float | None) -> str:
    return f"{limit:g} MB/s" if limit else "no limit"


class Agent:
    def __init__(self, a: argparse.Namespace) -> None:
        self.a = a
        self.url = f"{a.nodes_url.rstrip('/')}/api/copies/{a.id}/report"
        self.control_dir = tempfile.mkdtemp(prefix="copy-agent-")
        self.dest = Dest(a.dest, self.control_dir)
        self.verify_text = Path(a.verify).read_text() if a.verify else ""
        self.files = source_files(a.src, a.exclude)
        self.total = sum(self.files.values())
        self.want = {"paused": False, "limit": float(a.limit)}   # until the homelab says otherwise
        self.state, self.error, self.file = "starting", "", ""
        self.proc: subprocess.Popen | None = None
        self.proc_limit: float | None = None
        self.proc_started = 0.0
        self.stopping = False
        self.fails, self.retry_at = 0, 0.0
        self.sizes: dict[str, int] = {}
        self.sizes_error = ""
        self.done, self.files_done = 0, 0
        self.samples: collections.deque[tuple[float, int]] = collections.deque()
        self.events: collections.deque[str] = collections.deque(maxlen=40)
        self.out: collections.deque[str] = collections.deque(maxlen=30)
        self.unreachable = False
        self.quit = threading.Event()

    def event(self, msg: str) -> None:
        line = time.strftime("%H:%M:%S ") + msg
        print(line, flush=True)
        self.events.append(line)

    # ── rsync ────────────────────────────────────────────────────────────────
    def start(self) -> None:
        limit = self.want["limit"]
        cmd = (["nice", "-n", "19"] if shutil.which("nice") else []) + (["ionice", "-c3"] if shutil.which("ionice") else [])
        cmd += [self.a.rsync, "-rt", "--partial", "--append-verify", "--no-inc-recursive", "--info=progress2,name1",
                "--outbuf=L", f"--timeout={self.a.io_timeout}"]
        if self.dest.host:
            cmd += ["-e", shlex.join(SSH)]
        if limit:
            cmd.append(f"--bwlimit={max(1, round(limit * 1024))}")
        cmd += [f"--exclude={x}" for x in self.a.exclude] + [self.a.src, self.a.dest]
        self.out.clear()
        self.samples.clear()  # the speed of this run only, not of a pause before it
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                     start_new_session=True)
        self.proc_limit, self.proc_started, self.stopping = limit, time.time(), False
        threading.Thread(target=self._read, args=(self.proc,), daemon=True).start()
        self.state = "copying"
        self.event(f"rsync started ({mb(limit)})")

    def _read(self, proc: subprocess.Popen) -> None:
        buf = b""
        while True:
            chunk = proc.stdout.read1(65536)
            if not chunk:
                break
            *lines, buf = re.split(rb"[\r\n]", buf + chunk)
            for raw in lines:
                line = raw.decode("utf-8", "replace").strip()
                if not line or PROGRESS.match(line):
                    continue
                if line in self.files:
                    self.file = line
                else:
                    self.out.append(line)

    def stop(self, why: str) -> None:
        p = self.proc
        if not p:
            return
        self.stopping = True
        self.event(f"stopping rsync: {why}")
        try:
            p.send_signal(signal.SIGINT)
            p.wait(STOP_WAIT_S)
        except ProcessLookupError:
            pass
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()
        try:
            os.killpg(p.pid, signal.SIGTERM)  # what's left of its session (ssh)
        except (ProcessLookupError, PermissionError):
            pass
        self.proc, self.proc_limit = None, None

    def reap(self) -> None:
        p = self.proc
        if not p or p.poll() is None:
            return
        self.proc, self.proc_limit = None, None
        if self.stopping:
            return
        code = p.returncode
        if code == 0:
            self.refresh()
            if self.files_done == len(self.files):
                return self.copied()
            msg = f"rsync finished, but {len(self.files) - self.files_done} file(s) aren't complete on the destination"
        else:
            tail = [ln for ln in self.out if ln.startswith(("rsync", "ssh", "Connection", "packet_write"))][-3:]
            msg = f"rsync stopped with code {code}" + (": " + " / ".join(tail or list(self.out)[-2:]) if self.out else "")
        if time.time() - self.proc_started > 120:
            self.fails = 0  # it had been going for a while: start the backoff over
        delay = BACKOFF[min(self.fails, len(BACKOFF) - 1)]
        self.fails += 1
        self.state, self.error, self.retry_at = "waiting", msg, time.time() + delay
        self.event(f"{msg}; trying again in {delay} s")

    def copied(self) -> None:
        self.fails, self.error, self.file = 0, "", ""
        if not self.verify_text:
            self.state = "done"
            self.event(f"copied: {len(self.files)} files, {self.total:,} bytes")
            return
        self.state = "verifying"
        self.event(f"copied; checking the MD5 of {len(self.verify_text.splitlines())} files on the destination")
        threading.Thread(target=self._verify, daemon=True).start()

    def _verify(self) -> None:
        try:
            bad = self.dest.md5_check(self.verify_text)
        except Exception as e:  # can't check: try the whole thing again a bit later
            self.state, self.error, self.retry_at = "waiting", str(e), time.time() + 60
            self.event(f"{e}; checking again in 60 s")
            return
        if bad:
            self.state = "failed"
            self.error = f"{len(bad)} file(s) differ on the destination: " + ", ".join(bad[:5]) + (" …" if len(bad) > 5 else "")
            self.event(self.error)
        else:
            self.state = "done"
            self.event(f"verified: all {len(self.verify_text.splitlines())} files match")

    # ── the loop ─────────────────────────────────────────────────────────────
    def refresh(self) -> None:
        try:
            self.sizes, self.sizes_error = self.dest.sizes(), ""
        except Exception as e:  # keep the last sizes
            self.sizes_error = str(e)
        self.done = sum(min(self.sizes.get(p, 0), n) for p, n in self.files.items())
        self.files_done = sum(1 for p, n in self.files.items() if self.sizes.get(p) == n)
        now = time.time()
        self.samples.append((now, self.done))
        while self.samples and now - self.samples[0][0] > SPEED_WINDOW_S:
            self.samples.popleft()

    def speed(self) -> int:
        if self.state != "copying" or len(self.samples) < 2:
            return 0
        (t0, d0), (t1, d1) = self.samples[0], self.samples[-1]
        return max(0, int((d1 - d0) / max(0.1, t1 - t0)))

    def report(self) -> bool:
        body = {"title": self.a.title, "src": self.a.src, "dest": self.a.dest, "host": self.a.host,
                "state": self.state, "done": self.done, "total": self.total, "files": len(self.files),
                "filesDone": self.files_done, "speed": self.speed(),
                "file": self.file if self.state == "copying" else "", "error": self.error or self.sizes_error,
                "verify": bool(self.verify_text), "wish": self.want,
                "applied": {"paused": self.state == "paused", "limit": self.proc_limit},
                "log": list(self.events)[-30:]}
        try:
            req = urllib.request.Request(self.url, data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=5) as r:
                w = json.loads(r.read()).get("want") or {}
            self.want = {"paused": w.get("paused") is True, "limit": float(w.get("limit") or 0)}
        except Exception as e:
            if not self.unreachable:
                self.event(f"can't reach the homelab ({e}); carrying on as last told")
                self.unreachable = True
            return False
        if self.unreachable:
            self.event("the homelab answers again")
            self.unreachable = False
        return True

    def tick(self) -> None:
        self.reap()
        if self.state in ("verifying", "done", "failed"):
            return
        if self.want["paused"]:
            if self.proc:
                self.stop("paused from the page")
            if self.state != "paused":
                self.event("paused")
            self.state, self.error, self.retry_at = "paused", "", 0.0
            return
        if self.proc and self.proc_limit != self.want["limit"]:
            self.stop(f"speed limit {mb(self.proc_limit)} -> {mb(self.want['limit'])}")
        if not self.proc and time.time() >= self.retry_at:
            self.error = ""
            self.start()

    def run(self) -> int:
        self.event(f"{self.a.title}: {len(self.files)} files, {self.total:,} bytes, {self.a.src} -> {self.a.dest}")
        next_report, ended_at = 0.0, 0.0
        while not self.quit.is_set():
            if time.time() >= next_report:
                self.refresh()
                told = self.report()
                next_report = time.time() + self.a.every
                if self.state in ("done", "failed"):
                    ended_at = ended_at or time.time()
                    if told or time.time() - ended_at > self.a.give_up:
                        break
            self.tick()
            self.quit.wait(min(0.5, self.a.every))
        if self.state not in ("done", "failed"):
            self.stop("the agent was stopped")
            self.state = "stopped"
            self.event("stopped; run the agent again to carry on")
            self.refresh()
            self.report()
        shutil.rmtree(self.control_dir, ignore_errors=True)
        return {"done": 0, "failed": 1}.get(self.state, 3)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--id", required=True, help="the copy's id on the page: [a-z0-9_-], up to 40")
    ap.add_argument("--title", required=True)
    ap.add_argument("--master", default="192.168.1.11:8080", help="the homelab page's host:port")
    ap.add_argument("--nodes-url", help="the nodes service's base URL (default http://<master>/svc/nodes)")
    ap.add_argument("--limit", type=float, default=0, help="MB/s to start with (0: none); the page can change it")
    ap.add_argument("--exclude", action="append", default=[])
    ap.add_argument("--verify", help="md5sum list to check on the destination once copied")
    ap.add_argument("--every", type=float, default=3.0, help="seconds between check-ins")
    ap.add_argument("--io-timeout", type=int, default=180, help="rsync's --timeout")
    ap.add_argument("--give-up", type=float, default=END_REPORT_S,
                    help="seconds a finished agent keeps trying to tell the homelab")
    ap.add_argument("--rsync", default="rsync")
    ap.add_argument("--host", default=socket.gethostname(), help="this machine's name on the page")
    ap.add_argument("src")
    ap.add_argument("dest")
    a = ap.parse_args(argv)
    if not ID.match(a.id):
        ap.error("--id: lowercase letters, digits, _ and -, up to 40")
    if not os.path.isdir(a.src):
        ap.error(f"{a.src}: not a folder")
    a.src, a.dest = a.src.rstrip("/") + "/", a.dest.rstrip("/") + "/"
    a.nodes_url = a.nodes_url or f"http://{a.master}/svc/nodes"
    lock = open(os.path.join(tempfile.gettempdir(), f"copy-agent-{a.id}.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print(f"another agent is already running copy {a.id}", file=sys.stderr)
        return 2
    agent = Agent(a)
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda *_: agent.quit.set())
    return agent.run()


if __name__ == "__main__":
    sys.exit(main())
