"""Builds with nix, one at a time, in the order asked: the stick's image, each
follower's system, and harmonia.

Every result is kept alive by an --out-link. Those under <state>/roots are also what
the cache may serve: the closure of those links and nothing else (see cache.py).
"""
from __future__ import annotations

import logging
import os
import queue
import subprocess
import threading
from pathlib import Path
from typing import Callable

from . import util as U

log = logging.getLogger("nodes")
BUILD_TIMEOUT_S = 3 * 3600


class BuildError(Exception):
    pass


class Builder:
    def __init__(self, state: Path, flake: Path, nixpkgs: str) -> None:
        self.state, self.flake, self.nixpkgs = state, flake, nixpkgs
        self.roots = state / "roots"
        self.roots.mkdir(parents=True, exist_ok=True)
        self.jobs: queue.Queue = queue.Queue()
        self.busy = ""  # what's building now
        threading.Thread(target=self._loop, daemon=True, name="builder").start()

    def submit(self, title: str, fn: Callable[[], None]) -> None:
        self.jobs.put((title, fn))

    def _loop(self) -> None:
        while True:
            title, fn = self.jobs.get()
            self.busy = title
            try:
                fn()
            except Exception:  # a job reports its own errors; this is a bug
                log.exception("build job %s", title)
            finally:
                self.busy = ""
                self.jobs.task_done()

    def build(self, attrs: list[str], link: Path, env: dict[str, str],
              say: Callable[[str], None]) -> list[str]:
        """nix build the flake's packages; returns their store paths in order. The
        first is linked at `link`, the next at link-1, link-2..."""
        cmd = [U.tool("nix"), *U.NIX_FLAGS, "build", "--impure", "--no-write-lock-file",
               "--print-build-logs", "--out-link", str(link)]
        if self.nixpkgs:
            cmd += ["--override-input", "nixpkgs", self.nixpkgs]
        cmd += [f"path:{self.flake}#{a}" for a in attrs]
        say("$ nix build " + " ".join(attrs))
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             errors="replace", env={**os.environ, **env}, cwd=self.state)
        timer = threading.Timer(BUILD_TIMEOUT_S, p.kill)
        timer.start()
        errors, last = [], ""
        try:
            assert p.stdout
            for line in p.stdout:
                line = line.rstrip()
                if not line:
                    continue
                say(line)
                last = line
                if line.startswith("error:") or errors and line.startswith("       "):
                    errors.append(line.strip())
        finally:
            rc = p.wait()
            timer.cancel()
            if p.stdout:
                p.stdout.close()
        if rc:
            raise BuildError(" ".join(errors[:3]) or last or f"nix build exited {rc}")
        return [os.path.realpath(link if i == 0 else link.with_name(f"{link.name}-{i}"))
                for i in range(len(attrs))]

    def drop(self, name: str) -> None:
        """Forget a root (and its -N siblings): the next GC may take what only it held."""
        for p in self.roots.glob(f"{name}*"):
            if p.name == name or p.name.startswith(name + "-") and p.name[len(name) + 1:].isdigit():
                p.unlink(missing_ok=True)

    def closure_hashes(self) -> set[str]:
        """Hash parts of every store path the roots need."""
        links = [os.path.realpath(p) for p in self.roots.iterdir() if p.is_symlink() and p.exists()]
        if not links:
            return set()
        out = subprocess.run([U.tool("nix-store"), "--query", "--requisites", *links],
                             capture_output=True, text=True, timeout=300, check=True).stdout
        return {Path(line).name[:32] for line in out.split()}
