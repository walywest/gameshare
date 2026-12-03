"""What the NixOS unit knows and does: facts about the box, its config files,
system generations, and root jobs.

Root work goes through a ``Root`` (server.py binds one to an unlocked
session). Anything that takes more than a moment (rebuilds, garbage
collection, the console) runs as a *job*: a transient root systemd unit, so a
homelab restart or a dropped connection can't cut a `nixos-rebuild switch`
off halfway. Its output goes to a log file, and it writes its exit code next
to it when done.

Every activation (switch, test, switching generation) arms an auto-rollback:
a root timer that goes back to the previous generation after CONFIRM_S
seconds unless the job is confirmed first. If a new config cuts the network,
nobody can confirm, and the box puts itself back.
"""
from __future__ import annotations

import base64
import difflib
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Protocol


def _path(env: str, default: str) -> Path:
    return Path(os.environ.get(env) or default)


CONFIG = _path("NIXOS_ADMIN_CONFIG", "/etc/nixos")
PROFILES = _path("NIXOS_ADMIN_PROFILES", "/nix/var/nix/profiles")
CURRENT = _path("NIXOS_ADMIN_CURRENT", "/run/current-system")
BOOTED = _path("NIXOS_ADMIN_BOOTED", "/run/booted-system")
STATE = _path("NIXOS_ADMIN_STATE", str(Path.home() / ".local/state/homelab-nixos"))
JOBDIR = _path("NIXOS_ADMIN_JOBDIR", "/var/lib/homelab-nixos/jobs")
SYSTEMD_RUN = os.environ.get("NIXOS_ADMIN_SYSTEMD_RUN") or "systemd-run"
SYSTEM_PROFILE = PROFILES / "system"
UNIT_PREFIX = "homelab-nixos"
CONFIRM_S = int(os.environ.get("NIXOS_ADMIN_CONFIRM_S") or 180)
MAX_FILES = 2000
MAX_FILE_BYTES = 2 << 20
LOG_TAIL = 256 << 10      # bytes of a job log returned at once

# Jobs that change the system run one at a time; the console can run beside them.
EXCLUSIVE = {"rebuild", "update", "generation", "delete-generations", "gc", "optimise"}


class Root(Protocol):
    def run(self, command: str, timeout: float = 120.0) -> tuple[int, str]: ...


class ActionError(Exception):
    """A request that can't be done as asked (bad path, busy, not NixOS...)."""


class ValidationError(ActionError):
    """A .nix file that doesn't parse."""


def q(s: str | Path) -> str:
    return shlex.quote(str(s))


def _read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def _real(path: Path) -> str:
    try:
        return os.path.realpath(path)
    except OSError:
        return ""


# ── facts ────────────────────────────────────────────────────────────────────
def is_nixos() -> bool:
    return Path("/etc/NIXOS").exists() or (CURRENT / "nixos-version").exists()


def generations() -> list[dict]:
    """System generations, newest first. ``current`` is running now,
    ``booted`` is what the box last booted, ``default`` is what it boots next."""
    cur, booted, default = _real(CURRENT), _real(BOOTED), _real(SYSTEM_PROFILE)
    out = []
    try:
        links = list(PROFILES.glob("system-*-link"))
    except OSError:
        links = []
    for link in links:
        m = re.fullmatch(r"system-(\d+)-link", link.name)
        if not m:
            continue
        target = _real(link)
        kernel = ""
        try:
            mods = sorted(p.name for p in (Path(target) / "kernel-modules/lib/modules").iterdir())
            kernel = mods[0] if mods else ""
        except OSError:
            pass
        out.append({"number": int(m.group(1)), "date": link.lstat().st_mtime,
                    "version": _read(Path(target) / "nixos-version"), "kernel": kernel,
                    "current": target == cur, "booted": target == booted, "default": target == default})
    out.sort(key=lambda g: g["number"], reverse=True)
    return out


def facts() -> dict:
    gens = generations()
    try:
        st = os.statvfs("/nix" if Path("/nix").exists() else "/")
        free, total = st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize
    except OSError:
        free = total = 0
    return {"nixos": is_nixos(), "version": _read(CURRENT / "nixos-version"),
            "hostname": socket.gethostname(), "config_dir": str(CONFIG),
            "flake": (CONFIG / "flake.nix").exists(),
            "generation": next((g["number"] for g in gens if g["current"]), None),
            "booted": next((g["number"] for g in gens if g["booted"]), None),
            "default": next((g["number"] for g in gens if g["default"]), None),
            "generations": len(gens), "nix_free": free, "nix_total": total,
            "confirm_s": CONFIRM_S, "pending": JOBS.pending()}


def require_nixos() -> None:
    if not is_nixos():
        raise ActionError("this box isn't running NixOS, so there's nothing to manage")


# ── config files ─────────────────────────────────────────────────────────────
def safe_path(rel: str) -> Path:
    """A path inside the config folder. Refuses anything that leaves it,
    through .. or a symlink."""
    rel = (rel or "").strip().lstrip("/")
    if not rel or any(p in ("", ".", "..") for p in rel.split("/")):
        raise ActionError("bad path")
    base = _real(CONFIG)
    path = CONFIG / rel
    if not _real(path).startswith(base + os.sep):
        raise ActionError("that path leaves the config folder")
    return path


def _rel(path: Path) -> str:
    return str(path.relative_to(CONFIG))


def list_files(root: Root | None) -> list[dict]:
    """Every file in the config folder, skipping .git and build results."""
    files: list[dict] = []
    blocked = not os.access(CONFIG, os.R_OK | os.X_OK)
    for dirpath, dirnames, filenames in os.walk(CONFIG, onerror=lambda e: None):
        dirnames[:] = [d for d in dirnames if d not in (".git", "result")]
        if not os.access(dirpath, os.R_OK | os.X_OK):
            blocked = True
        for name in filenames:
            p = Path(dirpath) / name
            try:
                st = p.stat()
            except OSError:
                blocked = True
                continue
            files.append({"path": _rel(p), "size": st.st_size, "mtime": st.st_mtime})
            if len(files) >= MAX_FILES:
                break
    if blocked and root is not None:
        code, out = root.run(f"find {q(CONFIG)} -name .git -prune -o -type f -printf '%P\\t%s\\t%T@\\n'")
        if code == 0:
            files = []
            for line in out.splitlines()[:MAX_FILES]:
                parts = line.split("\t")
                if len(parts) == 3 and parts[0]:
                    files.append({"path": parts[0], "size": int(parts[1]), "mtime": float(parts[2])})
    files.sort(key=lambda f: (f["path"].count("/"), f["path"]))
    return files


def read_file(rel: str, root: Root | None) -> dict:
    path = safe_path(rel)
    try:
        data = path.read_bytes()
    except PermissionError:
        if root is None:
            raise ActionError("that file is root's only; unlock first")
        code, out = root.run(f"base64 -w0 {q(path)}")
        if code != 0:
            raise ActionError(out.strip()[-300:] or "couldn't read it")
        lines = out.strip().splitlines()
        data = base64.b64decode(lines[-1] if lines else "")
    except (FileNotFoundError, IsADirectoryError):
        raise ActionError("no such file")
    if len(data) > MAX_FILE_BYTES:
        raise ActionError("that file is too big to edit here")
    st = path.stat()
    return {"path": _rel(path), "content": data.decode("utf-8", "replace"),
            "mode": oct(st.st_mode & 0o777), "size": len(data)}


def _nix_instantiate() -> str | None:
    if os.environ.get("NIXOS_ADMIN_NIX_INSTANTIATE"):
        return os.environ["NIXOS_ADMIN_NIX_INSTANTIATE"]
    found = shutil.which("nix-instantiate")
    if found:
        return found
    fallback = "/run/current-system/sw/bin/nix-instantiate"
    return fallback if os.path.exists(fallback) else None


def parse_check(content: str, rel: str) -> str | None:
    """None when the Nix text parses, else the parser's complaint. Skipped
    (None) when nix-instantiate isn't there: a dry-build still catches it."""
    exe = _nix_instantiate()
    if not exe or not rel.endswith(".nix"):
        return None
    tmp = _tmp_file(content.encode())
    try:
        r = subprocess.run([exe, "--parse", str(tmp)], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    finally:
        tmp.unlink(missing_ok=True)
    if r.returncode == 0:
        return None
    return (r.stderr or r.stdout).replace(str(tmp), rel).strip()[-1500:] or "doesn't parse"


def _tmp_file(data: bytes) -> Path:
    d = STATE / "tmp"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    p = d / secrets.token_hex(8)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return p


def _backup_dir(rel: str) -> Path:
    return STATE / "backups" / rel


def _backup(rel: str, content: str) -> str:
    d = _backup_dir(rel)
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    name = time.strftime("%Y%m%d-%H%M%S") + f"-{secrets.token_hex(2)}"
    fd = os.open(d / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)   # configs can hold secrets
    with os.fdopen(fd, "w") as f:
        f.write(content)
    return name


def diff(rel: str, old: str, new: str) -> str:
    return "".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True),
                                        fromfile=f"a/{rel}", tofile=f"b/{rel}"))


def write_file(rel: str, content: str, root: Root, force: bool = False) -> dict:
    """Save a config file: check it parses, back up what's there, then put
    it in place as root, keeping its mode and owner."""
    path = safe_path(rel)
    rel = _rel(path)
    if len(content.encode()) > MAX_FILE_BYTES:
        raise ActionError("too big")
    err = parse_check(content, rel)
    if err and not force:
        raise ValidationError(err)
    old = read_file(rel, root)["content"] if path.exists() else None
    backup = _backup(rel, old) if old is not None else None
    if path.exists():
        st = path.stat()
        mode, uid, gid = st.st_mode & 0o777, st.st_uid, st.st_gid
    else:
        parent = path.parent if path.parent.exists() else CONFIG
        pst = parent.stat()
        mode, uid, gid = 0o644, pst.st_uid, pst.st_gid
    tmp = _tmp_file(content.encode())
    try:
        code, out = root.run(f"install -D -m {mode:o} -o {uid} -g {gid} {q(tmp)} {q(path)}")
    finally:
        tmp.unlink(missing_ok=True)
    if code != 0:
        raise ActionError(out.strip()[-400:] or "couldn't write it")
    warnings = [f"saved although it doesn't parse: {err}"] if err else []
    if old is None:
        untracked = _git_track(path)
        if untracked:
            warnings.append(untracked)
    return {"path": rel, "backup": backup, "diff": diff(rel, old or "", content),
            "warning": "; ".join(warnings) or None}


def _git_track(path: Path) -> str | None:
    """A flake in a git repo only sees files git knows about, so a new file is
    added with --intent-to-add (tracked, nothing staged). Runs as the unit's
    user, who owns a config in a home folder. Returns a warning if that fails."""
    try:
        inside = subprocess.run(["git", "-C", str(CONFIG), "rev-parse", "--is-inside-work-tree"],
                                capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None              # no git: nothing to track
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        return None
    r = subprocess.run(["git", "-C", str(CONFIG), "add", "--intent-to-add", "--", str(path.relative_to(CONFIG))],
                       capture_output=True, text=True, timeout=20)
    if r.returncode != 0:
        return (f"new file isn't tracked by git, so the flake won't see it: run `git add -N {_rel(path)}` "
                f"in {CONFIG} ({(r.stderr or r.stdout).strip()[:200]})")
    return None


def delete_file(rel: str, root: Root) -> dict:
    path = safe_path(rel)
    rel = _rel(path)
    backup = _backup(rel, read_file(rel, root)["content"])
    code, out = root.run(f"rm -f {q(path)}")
    if code != 0:
        raise ActionError(out.strip()[-400:] or "couldn't delete it")
    return {"path": rel, "backup": backup}


def backups(rel: str) -> list[dict]:
    d = _backup_dir(_rel(safe_path(rel)))
    if not d.is_dir():
        return []
    return sorted(({"name": p.name, "size": p.stat().st_size, "mtime": p.stat().st_mtime}
                   for p in d.iterdir() if p.is_file()), key=lambda b: b["name"], reverse=True)


def read_backup(rel: str, name: str) -> str:
    if not re.fullmatch(r"[0-9a-f-]+", name or ""):
        raise ActionError("bad backup name")
    p = _backup_dir(_rel(safe_path(rel))) / name
    if not p.is_file():
        raise ActionError("no such backup")
    return p.read_text()


# ── jobs ─────────────────────────────────────────────────────────────────────
class Jobs:
    """Root jobs as transient systemd units.

    Root-owned files in JOBDIR: <id>.sh (the job), <id>.undo.sh (its
    auto-rollback), <id>.exit (exit code, once done), <id>.rolled (rolled
    back). <id>.log is created there owned by the homelab user so it can be
    read, but in a folder only root writes to, so it can't be swapped for a
    symlink that root would then write through. Root never runs anything the
    homelab user could still change: root copies the scripts in itself.

    In the state folder: <id>.json (what the job is), and confirm/<id>, which
    keeps an activation. That one is the homelab user's on purpose: all it
    can do is stop a rollback.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()

    @property
    def meta_dir(self) -> Path:
        return STATE / "jobs"

    def _meta(self, jid: str) -> dict | None:
        if not re.fullmatch(r"[0-9a-f]+", jid or ""):
            return None
        try:
            return json.loads((self.meta_dir / f"{jid}.json").read_text())
        except (OSError, ValueError):
            return None

    def start(self, root: Root, kind: str, title: str, command: str,
              rollback: str | None = None, prev: int | None = None) -> dict:
        """Start ``command`` as root in its own unit. With ``rollback``, a
        successful run arms the auto-rollback timer, which runs ``rollback``
        unless the job is confirmed within CONFIRM_S seconds."""
        with self.lock:
            if kind in EXCLUSIVE:
                busy = next((j for j in self.list() if j["kind"] in EXCLUSIVE and j["state"] == "running"), None)
                if busy:
                    raise ActionError(f"busy with {busy['title']}; wait until it's done")
            if rollback and self.pending():
                raise ActionError("the last activation still waits for confirmation: confirm it first")
            for d in (self.meta_dir, STATE / "confirm"):
                d.mkdir(parents=True, exist_ok=True, mode=0o700)
            jid = time.strftime("%Y%m%d%H%M%S") + secrets.token_hex(3)
            job_sh, undo_sh = JOBDIR / f"{jid}.sh", JOBDIR / f"{jid}.undo.sh"
            log, exitf = JOBDIR / f"{jid}.log", JOBDIR / f"{jid}.exit"
            # systemd gives root units no HOME; Nix and git look there for their config.
            home = 'export HOME="${HOME:-/root}"'
            lines = [home, f"( {command}\n)", "code=$?"]
            undo_src = None
            if rollback:
                confirm, rolled = STATE / "confirm" / jid, JOBDIR / f"{jid}.rolled"
                undo_src = _tmp_file((
                    f"{home}\n"
                    f"[ -e {q(confirm)} ] && exit 0\n"
                    f"{{ echo; echo 'Not confirmed within {CONFIRM_S}s: rolling back to generation {prev}.'\n"
                    f"  {rollback} && echo 'Rolled back.' && touch {q(rolled)}\n"
                    f"}} >> {q(log)} 2>&1\n").encode())
                lines.append(
                    f"if [ $code -eq 0 ]; then {SYSTEMD_RUN} --unit={UNIT_PREFIX}-rollback-{jid} --collect --quiet"
                    f" --on-active={CONFIRM_S} --timer-property=AccuracySec=1s /bin/sh -l {q(undo_sh)}"
                    f" && echo && echo 'Auto-rollback armed: confirm within {CONFIRM_S}s, or it goes back"
                    f" to generation {prev}.' || code=$?; fi")
            lines.append(f"echo $code > {q(exitf)}")
            src = _tmp_file(("\n".join(lines) + "\n").encode())
            setup = [f"install -d -m 711 {q(JOBDIR)}",
                     f"install -m 700 {q(src)} {q(job_sh)}",
                     f"install -m 600 -o {os.getuid()} -g {os.getgid()} /dev/null {q(log)}"]
            if undo_src:
                setup.append(f"install -m 700 {q(undo_src)} {q(undo_sh)}")
            # Only "/bin/sh -l <file>" goes through systemd, which would expand
            # $ and % in a command line.
            setup.append(f"{SYSTEMD_RUN} --unit={UNIT_PREFIX}-{jid} --collect --quiet"
                         f" -p StandardOutput=append:{log} -p StandardError=append:{log}"
                         f" /bin/sh -l {q(job_sh)}")
            try:
                code, out = root.run(" && ".join(setup), timeout=60)
            finally:
                src.unlink(missing_ok=True)
                if undo_src:
                    undo_src.unlink(missing_ok=True)
            if code != 0:
                raise ActionError(f"couldn't start it: {out.strip()[-400:]}")
            meta = {"id": jid, "kind": kind, "title": title, "command": command,
                    "unit": f"{UNIT_PREFIX}-{jid}", "started": time.time(),
                    "rollback": bool(rollback), "prev": prev}
            (self.meta_dir / f"{jid}.json").write_text(json.dumps(meta))
            return self.view(jid)

    def view(self, jid: str, offset: int = 0) -> dict:
        meta = self._meta(jid)
        if meta is None:
            raise ActionError("no such job")
        exitf, log = JOBDIR / f"{jid}.exit", JOBDIR / f"{jid}.log"
        code = finished = None
        try:
            code = int(exitf.read_text().strip())
            finished = exitf.stat().st_mtime
        except (OSError, ValueError):
            pass
        state, deadline = "running", None
        if code is not None:
            state = "failed" if code else "done"
            if code == 0 and meta.get("rollback"):
                deadline = finished + CONFIRM_S
                if (STATE / "confirm" / jid).exists():
                    state = "confirmed"
                elif (JOBDIR / f"{jid}.rolled").exists():
                    state = "rolled back"
                elif time.time() < deadline:
                    state = "awaiting confirmation"
                else:
                    state = "rolling back"
        elif (time.time() - meta["started"] > 30 and time.time() - _mtime(log) > LOST_QUIET_S
              and not _unit_active(meta["unit"])):
            # Its unit is gone without an exit code: killed. A unit that just wrote
            # to its log isn't gone: systemctl fails for a moment while systemd
            # re-executes itself, which every switch does.
            state = "lost"
        try:
            size = log.stat().st_size
        except OSError:
            size = 0
        start = size if offset >= size else max(offset, size - LOG_TAIL)
        text = ""
        if start < size:
            with open(log, "rb") as f:
                f.seek(start)
                text = f.read().decode("utf-8", "replace")
        return {**meta, "state": state, "code": code, "finished": finished,
                "confirm_by": deadline if state == "awaiting confirmation" else None,
                "log": text, "log_from": start, "log_size": size}

    def list(self) -> list[dict]:
        try:
            ids = sorted((p.stem for p in self.meta_dir.glob("*.json")), reverse=True)[:50]
        except OSError:
            return []
        out = []
        for jid in ids:
            try:
                out.append(self.view(jid, offset=1 << 62))   # no log
            except ActionError:
                continue
        return out

    def pending(self) -> dict | None:
        """The activation waiting for confirmation, if any."""
        for j in self.list():
            if j["state"] == "awaiting confirmation":
                return {"id": j["id"], "title": j["title"], "confirm_by": j["confirm_by"],
                        "seconds_left": max(0, int(j["confirm_by"] - time.time()))}
        return None

    def confirm(self, jid: str) -> dict:
        """Keep an activation. No root needed: the rollback checks this file."""
        v = self.view(jid, offset=1 << 62)
        if v["state"] != "awaiting confirmation":
            raise ActionError(f"nothing to confirm: it's {v['state']}")
        (STATE / "confirm" / jid).touch()
        return self.view(jid, offset=1 << 62)

    def cancel(self, jid: str, root: Root) -> dict:
        meta = self._meta(jid)
        if meta is None:
            raise ActionError("no such job")
        root.run(f"systemctl stop {q(meta['unit'])}", timeout=60)
        return self.view(jid, offset=1 << 62)


LOST_QUIET_S = 60


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _unit_active(unit: str) -> bool:
    try:
        r = subprocess.run(["systemctl", "is-active", "--quiet", unit], timeout=10)
        return r.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return True      # can't tell: don't call it lost


JOBS = Jobs()


# ── operations ───────────────────────────────────────────────────────────────
REBUILD_ACTIONS = ("dry-build", "build", "test", "switch", "boot")


def _current() -> int | None:
    return next((g["number"] for g in generations() if g["current"]), None)


def _activate(number: int | None) -> str:
    return (f"nix-env -p {q(SYSTEM_PROFILE)} --switch-generation {number}"
            f" && {q(SYSTEM_PROFILE)}/bin/switch-to-configuration switch")


def _flake() -> str:
    """nixos-rebuild's --flake argument for the config folder, which needn't be
    /etc/nixos (the only place nixos-rebuild looks by itself)."""
    if not (CONFIG / "flake.nix").exists():
        return ""
    return f" --flake {q(str(CONFIG) + '#' + socket.gethostname())}"


def _keep_lock_owner(cmd: str) -> str:
    """Run cmd, then give flake.lock back to whoever owns the flake: Nix
    rewrites it as root, which would leave a root-owned file in the owner's
    repo. Keeps cmd's exit code."""
    if not (CONFIG / "flake.nix").exists():
        return cmd
    return (f"{cmd}; rc=$?; chown --reference={q(CONFIG / 'flake.nix')} {q(CONFIG / 'flake.lock')}"
            f" 2>/dev/null; exit $rc")


def rebuild(root: Root, action: str, upgrade: bool = False) -> dict:
    require_nixos()
    if action not in REBUILD_ACTIONS:
        raise ActionError(f"action must be one of {', '.join(REBUILD_ACTIONS)}")
    cmd = _keep_lock_owner(f"cd /tmp && nixos-rebuild {action}{_flake()}" + (" --upgrade" if upgrade else ""))
    title = f"nixos-rebuild {action}" + (" --upgrade" if upgrade else "")
    prev = _current()
    if action == "switch":
        return JOBS.start(root, "rebuild", title, cmd, rollback=_activate(prev), prev=prev)
    if action == "test":
        # `test` leaves the boot default alone, so going back is re-activating that.
        undo = f"{q(SYSTEM_PROFILE)}/bin/switch-to-configuration test"
        return JOBS.start(root, "rebuild", title, cmd, rollback=undo, prev=prev)
    return JOBS.start(root, "rebuild", title, cmd)


def update(root: Root) -> dict:
    require_nixos()
    if (CONFIG / "flake.nix").exists():
        return JOBS.start(root, "update", "nix flake update",
                          _keep_lock_owner(f"cd {q(CONFIG)} && nix flake update"))
    return JOBS.start(root, "update", "nix-channel --update", "nix-channel --update")


def switch_generation(root: Root, number: int) -> dict:
    require_nixos()
    if number not in {g["number"] for g in generations()}:
        raise ActionError(f"there's no generation {number}")
    prev = _current()
    if number == prev:
        raise ActionError(f"generation {number} is already running")
    return JOBS.start(root, "generation", f"switch to generation {number}", _activate(number),
                      rollback=_activate(prev), prev=prev)


def rollback(root: Root) -> dict:
    cur = _current()
    older = [g["number"] for g in generations() if cur is not None and g["number"] < cur]
    if not older:
        raise ActionError("there's no older generation to go back to")
    return switch_generation(root, max(older))


def delete_generations(root: Root, numbers: list[int] | None = None,
                       older_than_days: int | None = None) -> dict:
    require_nixos()
    gens = generations()
    keep = {g["number"] for g in gens if g["current"] or g["booted"] or g["default"]}
    if numbers:
        numbers = sorted({int(n) for n in numbers})
        if any(n in keep for n in numbers):
            raise ActionError("won't delete the running, booted or default generation")
        missing = [n for n in numbers if n not in {g["number"] for g in gens}]
        if missing:
            raise ActionError(f"there's no generation {missing[0]}")
        what, title = " ".join(map(str, numbers)), f"delete generations {', '.join(map(str, numbers))}"
    elif older_than_days and int(older_than_days) > 0:
        days = int(older_than_days)
        what, title = f"{days}d", f"delete generations older than {days} days"
    else:
        raise ActionError("say which generations, or how many days old")
    cmd = (f"nix-env -p {q(SYSTEM_PROFILE)} --delete-generations {what}"
           f" && /run/current-system/bin/switch-to-configuration boot")
    return JOBS.start(root, "delete-generations", title, cmd)


def gc(root: Root, older_than_days: int | None = None, all_old: bool = False) -> dict:
    require_nixos()
    if all_old:
        cmd, title = "nix-collect-garbage -d", "delete all old generations and collect garbage"
    elif older_than_days and int(older_than_days) > 0:
        days = int(older_than_days)
        cmd = f"nix-collect-garbage --delete-older-than {days}d"
        title = f"collect garbage, deleting generations older than {days} days"
    else:
        cmd, title = "nix-collect-garbage", "collect garbage"
    if all_old or older_than_days:
        cmd += " && /run/current-system/bin/switch-to-configuration boot"   # drop them from the boot menu
    return JOBS.start(root, "gc", title, cmd)


def optimise(root: Root) -> dict:
    require_nixos()
    return JOBS.start(root, "optimise", "nix-store --optimise", "nix-store --optimise")


def console(root: Root, command: str) -> dict:
    command = (command or "").strip()
    if not command:
        raise ActionError("no command")
    return JOBS.start(root, "run", command[:120], command)


# ── writing a USB stick (the follower installer, from the nodes service) ─────

STORE = _path("NIXOS_ADMIN_STORE", "/nix/store")
USB_DEV = re.compile(r"^/dev/sd[a-z]{1,3}$")
# Where a desktop (udisks) mounts a stick on its own. Those mounts the write
# takes down itself; anything mounted elsewhere is refused.
AUTOMOUNT = ("/run/media/", "/media/")


SYS_BIN = "/run/current-system/sw/bin"


def _tool(name: str) -> str:
    """A system program: the service's own PATH is short (devenv), so fall back to
    the system profile, where NixOS keeps util-linux."""
    found = shutil.which(name)
    if found:
        return found
    sys_bin = f"{SYS_BIN}/{name}"
    return sys_bin if os.access(sys_bin, os.X_OK) else name


def _disk(device: str) -> dict:
    """What lsblk says about a disk, read as the homelab user (no root needed)."""
    try:
        out = subprocess.run([_tool("lsblk"), "-J", "-b", "-o", "PATH,TYPE,TRAN,SIZE,VENDOR,MODEL,MOUNTPOINTS", device],
                             capture_output=True, text=True, timeout=20, check=True).stdout
        devs = json.loads(out)["blockdevices"]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as e:
        raise ActionError(f"can't find {device}: {e}") from None
    if not devs:
        raise ActionError(f"can't find {device}")
    d, mounts, inner, todo = devs[0], [], set(), list(devs)
    while todo:
        x = todo.pop()
        mounts += [m for m in x.get("mountpoints") or [] if m]
        if x is not d:
            inner.add(x.get("type"))
        todo += x.get("children") or []
    model = " ".join(s.strip() for s in (d.get("vendor"), d.get("model")) if s and s.strip())
    return {"type": d.get("type"), "tran": d.get("tran"), "size": int(d.get("size") or 0),
            "model": model or "USB disk", "mounts": sorted(mounts), "inner": sorted(t for t in inner if t != "part")}


def usb_write_command(device: str, image: str) -> str:
    """The root job. It checks again what usb_write checked, at the moment it
    writes: device names change when sticks come and go. It takes down the
    desktop's automounts of the stick, and reads the stick back afterwards."""
    auto = "|".join(f"{p}*" for p in AUTOMOUNT)
    return "\n".join([
        f"dev={q(device)} img={q(image)}",
        "set -e -f",
        'if [ "$(lsblk -dnro TYPE,TRAN "$dev")" != "disk usb" ]; then echo "$dev is not a whole USB disk: not writing"; exit 1; fi',
        "if lsblk -nro TYPE \"$dev\" | grep -qvx 'disk\\|part'; then"
        ' echo "$dev holds more than plain partitions (encryption, LVM or RAID): not writing"; exit 1; fi',
        'for p in $(lsblk -nrpo PATH "$dev"); do',
        '  if grep -q "^$p " /proc/swaps; then echo "$p is in use as swap: not writing"; exit 1; fi',
        '  for m in $(findmnt -rn -S "$p" -o TARGET); do',
        f'    case "$m" in {auto}) ;; *) echo "$p is mounted at $m, which is not a desktop\'s mount of a stick: not writing"; exit 1;; esac',
        "  done",
        "done",
        f'case "$(readlink -f "$img")" in {q(STORE)}/*.iso) ;; *) echo "$img is not an image in the Nix store: not writing"; exit 1;; esac',
        'for p in $(lsblk -nrpo PATH "$dev"); do',
        '  if findmnt -rn -S "$p" >/dev/null; then',
        '    echo "Unmounting $p (the desktop mounted it)"',
        '    umount -A "$p" || { echo "Couldn\'t unmount $p: something has files open on it. Close them, or eject it on the server, and try again."; exit 1; }',
        "  fi",
        "done",
        'echo "Writing $img to $dev..."',
        'dd if="$img" of="$dev" bs=4M oflag=direct conv=fsync & pid=$!',
        "while kill -0 $pid 2>/dev/null; do sleep 5; kill -USR1 $pid 2>/dev/null || true; done",
        "wait $pid",
        "sync",
        'echo "Reading the stick back to check it (about a minute)..."',
        'blockdev --flushbufs "$dev"',
        'size=$(stat -c %s "$img")',
        'if ! dd if="$dev" bs=4M count="${size}B" status=none | cmp -s - "$img"; then',
        '  echo "The stick doesn\'t read back the same as the image: it may be failing. Try another stick."; exit 1',
        "fi",
        'echo "Checked: the stick reads back the same as the image."',
        'echo "Done: the stick is ready. Take it out and boot the new machine from it."',
    ])


def usb_write(root: Root, device: str, image: str) -> dict:
    """Write an installer image to a USB stick, erasing it. Only a whole USB disk
    with nothing mounted but a desktop's automounts (which the job unmounts), and
    only an .iso in the Nix store (which nothing can change), so root never
    writes what the homelab user could still edit."""
    device = (device or "").strip()
    if not USB_DEV.match(device):
        raise ActionError("pick a USB stick (/dev/sdX)")
    img = Path(os.path.realpath(image or "/"))
    if STORE not in img.parents or img.suffix != ".iso" or not img.is_file():
        raise ActionError("the image must be an .iso in the Nix store: build it first")
    d = _disk(device)
    if d["type"] != "disk" or d["tran"] != "usb":
        raise ActionError(f"{device} is not a whole USB disk")
    other = [m for m in d["mounts"] if not m.startswith(AUTOMOUNT)]
    if other:
        raise ActionError(f"{device} has {', '.join(other)} mounted, which is not a desktop's mount of a stick: "
                          "not writing to it")
    if d["inner"]:
        raise ActionError(f"{device} holds {', '.join(d['inner'])} volumes, not plain partitions: not writing to it")
    if d["size"] and img.stat().st_size > d["size"]:
        raise ActionError(f"the image ({img.stat().st_size >> 20} MB) doesn't fit on {device} ({d['size'] >> 20} MB)")
    busy = next((j for j in JOBS.list() if j["kind"] == "usb-write" and j["state"] == "running"), None)
    if busy:
        raise ActionError(f"busy with {busy['title']}; wait until it's done")
    title = f"write {img.name} to {device} ({d['model']}, {d['size'] / 1e9:.1f} GB)"
    return JOBS.start(root, "usb-write", title, usb_write_command(device, str(img)))
