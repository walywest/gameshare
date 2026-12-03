"""The master's package cache, for the stick and the followers.

harmonia serves this box's /nix/store as a Nix binary cache and signs what it sends
with the homelab key (util.ensure_key). It listens on a unix socket in a 0700
folder, so only this service reaches it. Requests come in at /svc/nodes/cache/ and
pass through allowed(): only paths that the builds under <state>/roots are made of
(the stick, the followers) go out. Without that, anyone on the LAN who learned a
store path could fetch any of the master's: its whole system, /etc files included.
"""
from __future__ import annotations

import http.client
import logging
import os
import re
import socket
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

from . import util as U
from .builds import Builder

log = logging.getLogger("nodes")

NARINFO = re.compile(r"^/([0-9a-z]{32})\.narinfo$")
NAR = re.compile(r"^/nar/[0-9a-z]+\.nar$")
HASH_Q = re.compile(r"(?:^|&)hash=([0-9a-z]{32})(?:&|$)")


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float = 60) -> None:
        super().__init__("localhost", timeout=timeout)
        self.unix_path = path

    def connect(self) -> None:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self.unix_path)
        self.sock = s


class Cache:
    def __init__(self, state: Path, builder: Builder, start: bool = True) -> None:
        self.state, self.builder = state, builder
        self.run = state / "run"
        self.run.mkdir(parents=True, exist_ok=True)
        os.chmod(self.run, 0o700)
        self.sock = self.run / "cache.sock"
        self.allowed: set[str] = set()
        self.status = "starting"
        self.error = ""
        self.lines: deque[str] = deque(maxlen=100)
        self.proc: subprocess.Popen | None = None
        self.stopping = False
        self.refresh()
        if start:
            threading.Thread(target=self._keep, daemon=True, name="cache").start()

    def refresh(self) -> None:
        """Re-read what may be served, after the roots changed."""
        try:
            self.allowed = self.builder.closure_hashes()
        except Exception as e:  # a missing nix-store mustn't take the service down
            log.warning("cache: can't list the roots' closures: %s", e)

    def info(self) -> dict:
        return {"state": self.status, "error": self.error, "paths": len(self.allowed)}

    # ── harmonia ─────────────────────────────────────────────────────────────
    def _harmonia(self) -> str:
        """harmonia from the nodes flake: the same nixpkgs the followers come from."""
        tools = self.state / "tools"
        tools.mkdir(exist_ok=True)
        link = tools / "harmonia"
        if not link.exists():
            self.status = "building"
            self.builder.build(["harmonia"], link, {}, self.lines.append)
        return str(link / "bin" / "harmonia-cache")

    def _keep(self) -> None:
        """Run harmonia; start it again when it stops, waiting longer each time."""
        backoff = 2.0
        while not self.stopping:
            started = time.time()
            try:
                exe = self._harmonia()
                U.ensure_key(self.state)
                conf = self.run / "harmonia.toml"
                conf.write_text(f'bind = "unix:{self.sock}"\npriority = 30\n'
                                f'sign_key_paths = ["{self.state / "cache-key.sec"}"]\n')
                self.sock.unlink(missing_ok=True)
                self.status = "starting"
                self.proc = subprocess.Popen([exe], env={**os.environ, "CONFIG_FILE": str(conf)},
                                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                             text=True, errors="replace")
                threading.Thread(target=self._ready, daemon=True).start()
                assert self.proc.stdout
                for line in self.proc.stdout:
                    self.lines.append(re.sub(r"\x1b\[[0-9;]*m", "", line.rstrip()))
                rc = self.proc.wait()
                if self.stopping:
                    return
                self.status, self.error = "failed", f"harmonia exited ({rc}): {self.lines[-1] if self.lines else ''}"
            except Exception as e:
                self.status, self.error = "failed", str(e)
            log.warning("cache: %s", self.error)
            if time.time() - started > 60:
                backoff = 2.0
            time.sleep(backoff)
            backoff = min(backoff * 2, 300)

    def _ready(self) -> None:
        for _ in range(100):
            if self.proc is None or self.proc.poll() is not None:
                return
            try:
                c = UnixHTTPConnection(str(self.sock), timeout=2)
                c.request("GET", "/nix-cache-info")
                if c.getresponse().status == 200:
                    self.status, self.error = "running", ""
                    return
            except OSError:
                pass
            time.sleep(0.1)

    def stop(self) -> None:
        self.stopping = True
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()

    # ── requests ─────────────────────────────────────────────────────────────
    def allowed_request(self, path: str, query: str) -> bool:
        if path == "/nix-cache-info":
            return True
        m = NARINFO.match(path)
        if m:
            return m.group(1) in self.allowed
        if NAR.match(path):
            m = HASH_Q.search(query)
            return bool(m) and m.group(1) in self.allowed
        return False

    def forward(self, method: str, path: str, query: str):
        """The harmonia response for an allowed request; the caller streams it."""
        c = UnixHTTPConnection(str(self.sock), timeout=120)
        c.request(method, path + ("?" + query if query else ""))
        return c.getresponse()
